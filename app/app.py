"""
app.py — asosiy Flask ilova (Render'da DOIMIY jarayon sifatida ishlaydi,
gunicorn orqali). Uch narsani birlashtiradi:

  1. Web dashboard + CRM (login qilingan admin/menejerlar uchun)
  2. Telegram bot webhook (guruh/shaxsiy chatdagi savol-javob + hisobotlar)
  3. Fon vazifalar (APScheduler): kunlik 09:00 hisobot, soatlik kuzatuv+
     avto-tuzatish, byudjet nazorati, lead-sync -- Vercel'dagi kabi tashqi
     cron-job.org shart emas, chunki bu yerda jarayon DOIMIY ishlaydi.
"""

import collections
import os
import re
import hmac
import json
import time
import secrets
import logging
import math
import threading
import contextvars
import html as html_stdlib
import datetime as dt
from collections import defaultdict

from markupsafe import Markup
from flask import Flask, request, jsonify, render_template, redirect, url_for, flash, Response, abort, g, send_from_directory
from flask import session as flask_session  # noqa: F401 -- ATAYLAB alias: `session` nomi butun faylda SQLAlchemy DB sessiyasi (`session = get_session()`) uchun ishlatiladi, Flask'ning o'z (cookie) sessiyasi bilan chalkashmasin
from flask_login import (
    LoginManager, UserMixin, login_user, logout_user, login_required,
    current_user,
)
from flask_wtf.csrf import CSRFProtect, CSRFError
from sqlalchemy import func
import requests
import meta_api
import meta_events
import payme_subscribe
import orchestrator
import budget_tracker
import kv_store
import monthly_report
import ig_benchmark
import guide_content
import ig_hot_leads
import permissions
import plans
import business_profile
import incomplete_leads
import manager_reporting
import lang as lang_module
import tz_utils
import db
from db import init_db, get_session, Manager, Lead, LeadNote, LeadStatusEvent, BotPrompt, CustomField, FunnelStage, CallRecord, Sale, AssistantUnanswered, Competitor, CompetitorAd, CompetitorAnalysis, Company, IgDmConversation, IgDmMessage, IgDmAdSource, CannedReply, ImpersonationLog, MetaEventLog, KVEntry, AdAutoActionLog
from dashboard_data import get_kpis, _date_preset_bounds_utc, custom_range_bounds_utc
import lead_analytics
import lead_sync
import call_sync
import call_analytics
import call_analysis
import kpi_bonus
import smm_sync
import smm_analytics
import ig_dm_sync
import ig_dm_analytics
import competitor_sync
import competitor_analytics
import integrations
# 2026-09, Meta Ads Autopilot (foydalanuvchi so'rovi: "Replix ... Ads
# Manager'dagi har bir maydonni boshidan o'zi to'ldirmasligi kerak"):
# AI reja + Ads Manager'ga o'xshash tasdiqlash sahifasi + Meta'ga nashr.
import campaign_draft
import company_context as company_context_module
import ai_campaign_planner
import campaign_media
import meta_publish
import autopilot_web
# 2026-09, Target Analizi: import qilingan/jonli kampaniyani Meta statistikasi
# + CRM lid sifati asosida diagnostika qilib, tasdiqlangan o'zgarishlarnigina
# jonli Meta kampaniyasiga qo'llaydigan AI vosita (avtopilotning bir bo'lagi).
import target_analysis
# 2026-09, Kreativ studiya (AI rasm-generatsiya): OpenAI fon + Pillow
# matn/logo qatlamlari, 20 ta shablon, PNG/PDF eksport, Autopilot mediasi.
import creative_carousel
import creative_studio
import creative_templates
import creative_web
from phone_utils import phone_key9

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("target-crm")

app = Flask(__name__)

# Raqobatchilar: Ad Library sahifasini o'qiydigan brauzer -- yoqilgan bo'lsa
# fonda tayyorlanadi (Docker'da allaqachon bor, native muhitda yuklab olinadi).
import adlib_scraper  # noqa: E402
adlib_scraper.ensure_browser_async()

# 2026-09, PRODUCTION xavfsizlik hodisasi (loglarda topildi: "TOKEN_ENCRYPTION_KEY
# HAM, FLASK_SECRET_KEY HAM sozlanmagan"): Render'da bu ikkala environment
# o'zgaruvchi sozlanmagan bo'lib chiqdi -- ya'ni sessiya cookie'lari VA
# bazadagi shifrlangan tokenlar (Meta, Payme karta, MoiZvonki) kodga QATTIQ
# YOZILGAN ("dev-secret-change-me" / crypto_util.py'dagi zaxira kalit), OMMAVIY
# GitHub repo'da ko'rinadigan kalit bilan "himoyalangan" edi -- bu amalda
# HIMOYASIZ degani. Bu ATAYLAB endi FAIL-FAST: Render muhitida (platforma
# avtomatik `RENDER=true` o'rnatadi) FLASK_SECRET_KEY sozlanmasa, ilova
# THIS SILENTLY XATO holatda ishga tushishi o'rniga darhol ishga tushmay
# qoladi -- operator buni loglarda DARHOL ko'radi (jim/sokin xavfsizlik
# tuynugi emas). Lokal ishlab chiqish/test muhitida (RENDER sozlanmagan)
# hech narsa o'zgarmaydi -- eski "dev-secret-change-me" zaxira davom etadi.
if os.environ.get("RENDER") and not os.environ.get("FLASK_SECRET_KEY", "").strip():
    raise RuntimeError(
        "FLASK_SECRET_KEY environment o'zgaruvchisi Render'da sozlanmagan. "
        "Xavfsizlik uchun ilova ATAYLAB ishga tushmaydi (aks holda sessiya "
        "cookie'lari va bazadagi shifrlangan tokenlar kodga qattiq yozilgan, "
        "GitHub'da ochiq ko'rinadigan kalit bilan himoyasiz qolar edi). "
        "Render dashboard -> Environment -> FLASK_SECRET_KEY (va tavsiya "
        "etilgan holda TOKEN_ENCRYPTION_KEY) qo'shing, so'ng qayta deploy qiling."
    )

app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-secret-change-me")

# 2026-09 xavfsizlik auditi: sessiya cookie bayroqlari ILGARI umuman
# sozlanmagan edi (Flask standarti: HttpOnly=True, lekin Secure=False,
# SameSite=None). Endi aniq: `HttpOnly` (JS o'qiy olmaydi -- XSS orqali
# sessiya o'g'irlashga qarshi), `SameSite=Lax` (CSRF'ga qo'shimcha qatlam,
# Flask-WTF tokeni bilan birga), `Secure` -- FAQAT production'da (Render
# HAR DOIM HTTPS beradi; lokal `http://localhost` ishlab chiqishda Secure
# cookie brauzer tomonidan umuman yuborilmaydi, shuning uchun `RENDER`
# ENV bo'lmasa o'chiq qoladi).
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = bool(os.environ.get("RENDER"))
# 2026-08, foydalanuvchi so'rovi: "sayt azgina qotvoti" -- brauzer statik
# fayllarni (logo PNG'lari, va h.k.) har sahifa o'tishida qayta so'ramasin
# deb keshlash muddatini uzaytiramiz (standart Flask minimal/keshsiz rejimda
# ishlaydi). 7 kun -- deploy qilinganda fayl nomi o'zgarmasa ham brauzer
# keshi juda uzoq "eskirib" qolmasligi uchun yetarlicha qisqa muddat.
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 60 * 60 * 24 * 7

# 2026-09, Item J xavfsizlik auditi (5-band, 🔴 KRITIK): CSRF himoyasi.
# ILGARI butun ilovada (sessiyaga asoslangan HAR bir <form method="post">)
# hech qanday CSRF token yo'q edi -- ya'ni boshqa saytdagi zararli forma
# yoki havola, admin login qilgan holda ochilsa, uning nomidan (brauzer
# sessiyasi orqali) amal bajarishi mumkin edi (masalan reklama byudjetini
# o'zgartirish, menejerni o'chirish, kompaniyani faolsizlantirish).
#
# Endi HAR bir POST/PUT/PATCH/DELETE so'rov sessiyaga bog'langan tokenni
# talab qiladi -- `templates/*.html`dagi har bir <form method="post">
# `csrf_token()` yashirin maydonini oldi, yagona AJAX (fetch) so'rov esa
# `X-CSRFToken` sarlavhasini yuboradi (`base.html`dagi <meta name="csrf-
# token">ga qarang).
#
# ISTISNO -- pastda `@csrf.exempt` bilan belgilangan 3 ta webhook route
# (`/api/webhook`, `/webhooks/instagram`, `/api/webhook/leads/<token>`):
# bular Telegram/Meta/tashqi CRM tomonidan SERVER-SERVERGA chaqiriladi,
# brauzer sessiyasi umuman yo'q, shuning uchun CSRF tokeni BO'LISHI HAM
# MUMKIN EMAS -- ularning o'z autentifikatsiyasi bor (URL'dagi maxfiy
# token yoki Meta'ning `X-Hub-Signature-256` imzosi).
csrf = CSRFProtect(app)


@app.errorhandler(CSRFError)
def _handle_csrf_error(e):
    flash("Sahifa muddati eskirdi -- iltimos, formani qayta to'ldirib yuboring.", "error")
    referrer = request.referrer
    if referrer and referrer.startswith(request.host_url):
        return redirect(referrer)
    return redirect(url_for("dashboard"))


login_manager = LoginManager(app)
login_manager.login_view = "login"

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
CRON_SECRET = os.environ.get("CRON_SECRET", "")

# 2026-09 xavfsizlik auditi (TOPILGAN KAMCHILIK): `/api/webhook` (Telegram)
# ILGARI HECH QANDAY autentifikatsiyasiz edi -- Meta webhook'idan
# (`X-Hub-Signature-256` imzo) farqli o'laroq, URL'ni bilgan ISTALGAN kishi
# soxta "Telegram update" (ixtiyoriy `chat.id` bilan) yuborib, bot
# buyruqlarini O'ZGA NOMIDAN ishga tushira olardi -- masalan platforma
# egasining chat ID'si bilan `/pause`/`/resume` (Meta reklamani to'xtatish),
# `/vazifa_off`, yoki AI-yordamchi javob-relesi orqali menejer web-suhbatiga
# soxta "admin javobi" yozish. Telegram buning uchun RASMIY mexanizm beradi:
# `setWebhook` chaqiruvida `secret_token=<maxfiy>` berilsa, Telegram HAR
# bir update'ga `X-Telegram-Bot-Api-Secret-Token: <maxfiy>` sarlavhasini
# qo'shadi -- boshqa hech kim buni bilmaydi.
#
# `TELEGRAM_WEBHOOK_SECRET` ENV o'rnatilgan bo'lsa -- sarlavha MOS
# KELMAGAN har bir so'rov 403 bilan RAD ETILADI (vaqt-hujumidan himoya
# uchun `hmac.compare_digest`). O'rnatilMAGAN bo'lsa -- ilova secret'ni
# O'ZI hosil qilib, Telegram'ga avtomatik ulaydi (pastga qarang).
TELEGRAM_WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()

# 2026-09-30 (docs/PLAN.md, 1-bosqich): ENV sozlanmagan bo'lsa ham webhook
# OCHIQ qolmasin. Ilova `FLASK_SECRET_KEY` + bot tokenidan BARQAROR (har
# restartda bir xil) secret hosil qiladi va ishga tushganda Telegram'dagi
# MAVJUD webhook URL'ini o'zgartirmasdan unga shu secret'ni qo'shadi
# (`_ensure_telegram_webhook_secret`). Telegram tasdiqlagach -- secret'siz
# har bir so'rov 403. Tasdiq olinmaguncha (masalan tarmoq xatosi) eski
# xatti-harakat saqlanadi, bot ishlashdan to'xtamaydi.
_TG_AUTO_SECRET = {"value": None, "active": False}


def _derived_telegram_webhook_secret() -> "str | None":
    flask_secret = os.environ.get("FLASK_SECRET_KEY", "")
    if not (TELEGRAM_TOKEN and flask_secret):
        return None
    return hmac.new(flask_secret.encode(), f"tg-webhook:{TELEGRAM_TOKEN}".encode(), "sha256").hexdigest()


def _ensure_telegram_webhook_secret() -> bool:
    """Telegram'dagi mavjud webhook'ga hosil qilingan secret'ni qo'shadi.
    URL va `allowed_updates` o'zgarmaydi. Muvaffaqiyatli bo'lsa `True`."""
    if TELEGRAM_WEBHOOK_SECRET:
        return True
    secret = _derived_telegram_webhook_secret()
    if not secret:
        logger.warning("Telegram webhook secret: bot tokeni yoki FLASK_SECRET_KEY yo'q -- himoya yoqilmadi.")
        return False
    _TG_AUTO_SECRET["value"] = secret
    try:
        info = requests.get(f"{TELEGRAM_API}/getWebhookInfo", timeout=15).json().get("result") or {}
        url = info.get("url")
        if not url:
            logger.warning("Telegram webhook o'rnatilmagan (getWebhookInfo: url bo'sh) -- secret qo'shilmadi.")
            return False
        payload = {"url": url, "secret_token": secret}
        if info.get("allowed_updates"):
            payload["allowed_updates"] = info["allowed_updates"]
        body = requests.post(f"{TELEGRAM_API}/setWebhook", json=payload, timeout=15).json()
        if body.get("ok"):
            _TG_AUTO_SECRET["active"] = True
            logger.info("Telegram webhook secret avtomatik yoqildi -- /api/webhook endi himoyalangan.")
            return True
        logger.error("Telegram setWebhook secret'ni rad etdi: %s", body.get("description"))
    except Exception as e:
        logger.error("Telegram webhook secret'ni yoqib bo'lmadi (%s).", type(e).__name__)
    return False


def _ensure_telegram_webhook_secret_with_retry(attempts: int = 5) -> None:
    """Fon oqimi: tarmoq xatosida 30s, 60s, 120s, ... kutib qayta urinadi."""
    for i in range(attempts):
        if _ensure_telegram_webhook_secret():
            return
        time.sleep(30 * (2 ** i))


def _telegram_webhook_authorized() -> bool:
    provided = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if TELEGRAM_WEBHOOK_SECRET:
        return bool(provided) and hmac.compare_digest(provided, TELEGRAM_WEBHOOK_SECRET)
    auto = _TG_AUTO_SECRET["value"]
    if auto and provided and hmac.compare_digest(provided, auto):
        return True
    if _TG_AUTO_SECRET["active"]:
        return False  # secret Telegram'da yoqilgan -- secret'siz so'rov soxta
    logger.warning("TELEGRAM webhook hali secret'siz -- so'rov vaqtincha qabul qilindi.")
    return True
KNOWLEDGE_BASE = orchestrator.KNOWLEDGE_BASE

# 2026-09, XATO TUZATISHI ("hammayoqda ulash ishlamayapti" -- Facebook
# "URL Blocked" xatosi): ILGARI Facebook OAuth redirect_uri
# `url_for(..., _external=True)` bilan qurilardi -- bu Flask'ning HAR
# QANDAY so'rov qaysi domendan (`target-yordamchi.onrender.com` yoki
# custom domen `replix.uz`) kelgan bo'lsa, O'SHA domenni qaytaradi. Meta
# esa OAuth callback URL'ni ANIQ, oldindan App Dashboard'da ro'yxatdan
# o'tgan qiymat bilan bitta-bitta solishtiradi -- shuning uchun admin
# `onrender.com` orqali kirib "Ulash"ni bossa (Facebook App'da faqat
# `replix.uz` versiyasi whitelist qilingan bo'lsa), Facebook "URL Blocked"
# deb rad etardi. Endi redirect_uri QAYSI domendan kirilganidan qat'iy
# nazar DOIM shu bitta, barqaror manzilga quriladi -- Facebook App
# Dashboard'da faqat shu BITTA URL whitelist qilingan bo'lsa kifoya.
APP_CANONICAL_BASE_URL = os.environ.get("APP_BASE_URL", "https://replix.uz").rstrip("/")


def _canonical_external_url(endpoint: str, **values) -> str:
    """`url_for(endpoint, _external=True)` o'rniga -- natija so'rov qaysi
    domendan kelganiga EMAS, `APP_CANONICAL_BASE_URL`ga bog'liq bo'ladi.
    Meta/Facebook kabi tashqi xizmatlarga ro'yxatdan o'tkazib qo'yiladigan
    (redirect_uri) manzillar uchun ishlatiladi."""
    return APP_CANONICAL_BASE_URL + url_for(endpoint, **values)

# 2026-09, foydalanuvchi so'rovi ("Админу должно видеться всё, какие
# компании создаются... если он нажал заплатить... сразу же активируя"):
# platforma egasi (SIZ)ning shaxsiy Telegram chat ID'ingiz (yoki alohida
# xabar kanali) -- shu yerga yangi ro'yxatdan o'tishlar VA "to'lov qildim"
# bosilganda xabar boradi. BO'SH bo'lsa -- shunchaki jim o'tkazib
# yuboriladi (xato bermaydi), chunki bu ixtiyoriy qulaylik, asosiy oqim
# emas. Qiymatni Render muhit o'zgaruvchisida (`PLATFORM_ALERTS_CHAT_ID`)
# o'rnating -- o'z Telegram ID'ingizni bilish uchun @userinfobot'ga
# yozing. TO'LIQ AVTOMATIK FAOLLASHTIRISH (PayMe kartasiga tushgan pulni
# Telegram kanalidan o'qib solishtirish) HALI YO'Q -- bu ALOHIDA, aniq
# texnik ma'lumot (bot tokeni + kanal ID + PayMe xabar shabloni) kerak
# bo'ladigan keyingi bosqich; hozircha bu xabar faqat SIZGA bildirishnoma
# beradi, faollashtirishni hamon SIZ `/companies` orqali qo'lda qilasiz.
PLATFORM_ALERTS_CHAT_ID = os.environ.get("PLATFORM_ALERTS_CHAT_ID", "").strip()


def _notify_platform_owner(text: str) -> None:
    if not PLATFORM_ALERTS_CHAT_ID or not TELEGRAM_TOKEN:
        return
    try:
        tg_send(int(PLATFORM_ALERTS_CHAT_ID), text)
    except Exception:
        logger.exception("Platforma egasiga bildirishnoma yuborib bo'lmadi")

# ---------------------------------------------------------------------------
# Web AI-yordamchisi uchun qo'shimcha "ohang" ko'rsatmasi (2026-08, NotebookLM
# orqali o'rganilgan Chatplace platformasi yondashuvi asosida). FAQAT web
# vidjeti (`/api/assistant`) uchun ishlatiladi -- Telegram bot o'zining
# xom KNOWLEDGE_BASE'ini o'zgarishsiz davom ettiradi, chunki bu ikkalasi
# alohida "shaxs" sifatida ko'rilgan (Telegram -- ichki jamoa uchun tezkor
# hisobot boti, web vidjet -- CRM ichidagi yordamchi).
#
# `[[UNANSWERED]]` -- modelga JAVOBINING OXIRIGA qo'shishni buyuruvchi
# yashirin belgi (foydalanuvchiga ko'rsatilmaydi, `api_assistant()` uni
# aniqlab olib tashlaydi va savolni admin ko'rishi uchun
# `AssistantUnanswered` jadvaliga yozadi) -- Chatplace'dagi "botda yo'q
# savolni admin uchun alohida ro'yxatga ajratish" tamoyilining analogi.
# ---------------------------------------------------------------------------
WEB_ASSISTANT_PERSONA = """Sen "Replix" tizimi ichidagi AI-yordamchisan. Suhbatdoshing -- shu tizimdan foydalanayotgan menejer yoki admin. Quruq, robot kabi emas, balki iliq, samimiy va professional ohangda -- xuddi jonli, tajribali hamkasb kabi gaplash.

Agar pastdagi BILIM BAZASI'da so'ralgan savolga ANIQ javob TOPILMASA:
- Hech qachon o'zingdan taxmin qilib, noaniq yoki noto'g'ri bo'lishi mumkin bo'lgan ma'lumot to'qib chiqarma.
- Javobingni shunday boshla: "Menda bu bo'yicha aniq ma'lumot yo'q, lekin ..." va bilganingcha eng yaqin foydali narsani taklif qil.
- Javobingning ENG OXIRIGA (boshqa hech qayerga emas) qatordan keyin aynan shu belgini qo'sh: [[UNANSWERED]]

Agar bilim bazasida yoki suhbat tarixida javob aniq bo'lsa -- oddiygina, ishonchli javob ber, [[UNANSWERED]] belgisini HECH QACHON qo'shma."""


def _web_assistant_system_prompt(company=None) -> str:
    """2026-09, foydalanuvchi so'rovi ("kompaniya haqida ma'lumotlarni...
    AI va shu bo'yicha javob bersin har doim"): `company` berilsa (admin
    Sozlamalar/ro'yxatdan o'tishda to'ldirgan bo'lsa), uning biznes profili
    (`business_profile.py`) promptga QO'SHIMCHA bo'lim sifatida qo'shiladi
    -- shu orqali yordamchi savolga javob berganda kompaniya nima sotishini,
    kimga sotishini va h.k.ni hisobga oladi. Profil bo'sh bo'lsa -- hech
    narsa qo'shilmaydi, xatti-harakat avvalgidek."""
    profile_block = business_profile.business_profile_summary_text(company)
    extra = f"\n\n---\n\n{profile_block}" if profile_block else ""
    return f"{WEB_ASSISTANT_PERSONA}\n\n---\n\n# BILIM BAZASI\n\n{KNOWLEDGE_BASE}{extra}"


def _log_unanswered_question(session, manager_name: str | None, question: str) -> None:
    try:
        manager_row = session.query(Manager).filter_by(username=current_user.username).first() if current_user.is_authenticated else None
        company_id = getattr(current_user, "company_id", None) if current_user.is_authenticated else None
        row = AssistantUnanswered(
            company_id=company_id,
            manager_id=manager_row.id if manager_row else None,
            manager_name=manager_name,
            question=question[:2000],
            origin="web",  # javob-relesi (pastga qarang) shu orqali qaysi mexanizm (web_chat_history vs Telegram) ishlatilishini biladi
        )
        session.add(row)
        session.commit()
    except Exception:
        logger.exception("Javobsiz savolni saqlashda xatolik")
        return

    # 2026-09, foydalanuvchi so'rovi ("AI ga savol bersayam javob beromasa
    # ai manga habar bersin"): AI-yordamchi javob TOPA OLMAGAN har bir
    # savol haqida platforma egasiga (`_daily_report_targets()` -- xuddi
    # kunlik hisobot/CPL hard-kill ogohlantirishi ketadigan guruh) DARHOL
    # Telegram xabari yuboriladi -- oldin bu faqat "Sozlamalar" sahifasidagi
    # ro'yxatda (aktiv tekshirib turishni talab qiladi) ko'rinardi.
    #
    # 2026-09 QO'SHIMCHA ("javob-relesi"): endi bu xabar `tg_send_tracked()`
    # bilan yuboriladi -- BIRINCHI muvaffaqiyatli yuborilgan nishonning
    # `message_id`si (o'sha chat_id bilan BIRGA) qatorga yoziladi, shunda
    # platforma egasi aynan SHU xabarga Telegram'da REPLY qilsa, webhook
    # javobni to'g'ri manager'ning web-suhbatiga qaytarib qo'ya oladi.
    # Qolgan (agar bo'lsa) nishonlarga ODATDAGIDEK (kuzatilmagan) xabar
    # ketaveradi -- barcha nishonlarga ogohlantirish borishi shart, faqat
    # BITTASI (birinchi muvaffaqiyatli) "javob eshiti"ga aylanadi.
    try:
        company_name = None
        if company_id:
            company_row = session.get(Company, company_id)
            company_name = company_row.name if company_row else None
        who_asked = manager_name or "noma'lum"
        text = (
            "\U0001F914 AI-yordamchi javob topolmadi\n"
            + (f"Kompaniya: {company_name}\n" if company_name else "")
            + f"Kim so'radi: {who_asked}\n"
            f"Savol: {question[:500]}\n\n"
            "↩️ Javob berish uchun shu xabarga REPLY qilib yozing -- javobingiz avtomatik shu odamga yetkaziladi."
        )
        tracked_saved = False
        for chat_id in _daily_report_targets():
            if not tracked_saved:
                result = tg_send_tracked(chat_id, text)
                if result.get("ok") and result.get("message_id"):
                    try:
                        row.notify_chat_id = str(chat_id)
                        row.notify_message_id = result["message_id"]
                        session.commit()
                    except Exception:
                        logger.exception("notify_message_id'ni saqlashda xatolik (row_id=%s)", row.id)
                    tracked_saved = True
            else:
                tg_send(chat_id, text)
    except Exception:
        logger.exception("Javobsiz savol haqida Telegram xabarini yuborishda xatolik")


# ---------------------------------------------------------------------------
# Conversions API (CAPI) -- lead-sifat/sotuv signalini Meta'ga qayta yuborish
# (2026-08, NotebookLM orqali o'rganilgan "Vena AI" konsepsiyasi asosida).
# Har doim try/except bilan o'raladi -- CAPI ulanmagan yoki vaqtincha
# ishlamayotgan bo'lishi CRM'ning asosiy amalini (status/sotuv saqlash)
# HECH QACHON to'xtatmasligi kerak.
# ---------------------------------------------------------------------------

# 2026-09: CAPI hodisa yuborish mantig'i endi `meta_events.py`da (event
# jurnali + qo'lda/Manual CAPI ma'lumotlarini ustuvor qilish + token
# muddati tugashini aniqlash bilan) -- pastdagi chaqiruvlar
# `meta_events.dispatch_*` funksiyalariga ishora qiladi.


# ---------------------------------------------------------------------------
# Flask-Login user wrapper
# ---------------------------------------------------------------------------

class ManagerUser(UserMixin):
    def __init__(self, manager: Manager):
        self.id = str(manager.id)
        self.username = manager.username
        self.full_name = manager.full_name
        self.role = manager.role
        self.phone_number = manager.phone_number
        self.telegram_user_id = manager.telegram_user_id
        self.allowed_modules = permissions.parse_allowed_modules(manager.allowed_modules)
        # 2026-08 (multi-tenant, item 5 -- obuna/to'lov tekshiruvi uchun kerak):
        # `Manager.company_id` hozircha DEYARLI barcha eski qatorlarda
        # "Company #1"ga (`ensure_default_company()`) ishora qiladi.
        self.company_id = manager.company_id


@login_manager.user_loader
def load_user(user_id):
    session = get_session()
    try:
        # Foydalanuvchi hali aniqlanmagan -- kompaniya konteksti yo'q, shuning
        # uchun ATAYLAB filtrsiz (fail-closed rejim: `db._apply_tenant_scope`).
        with db.unscoped():
            m = session.get(Manager, int(user_id))
            return ManagerUser(m) if m and m.is_active else None
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Multi-tenant 2-bosqich (2026-09, foydalanuvchi so'rovi: "hammasini hozir
# to'liq ajrat"): HAR BIR so'rov boshida joriy foydalanuvchining
# `company_id`sini `db.py`dagi markazlashtirilgan tenant-filtriga
# yetkazadi (`db._apply_tenant_scope()`ga qarang -- shu bitta joy orqali
# Lidlar/Sotuvlar/Menejerlar/Qo'ng'iroqlar/... HAMMASI avtomatik faqat
# JORIY kompaniya doirasida ko'rinadi).
#
# MUHIM: bu funksiya ENG BIRINCHI bo'lib ro'yxatdan o'tishi/ishlashi kerak
# (shuning uchun fayl boshiga, `_enforce_subscription()`dan OLDIN joylashtirildi)
# -- avval ANIQ `None`ga qaytarib, KEYIN haqiqiy qiymatni o'rnatadi. Bu
# ikki qadamlilik ATAYLAB: `current_user.is_authenticated`ga birinchi
# murojaat aynan shu yerda bo'ladi, bu esa Flask-Login'ning `load_user()`
# (yuqorida) chaqirilishiga sabab bo'ladi -- u esa `session.get(Manager,
# ...)` ishlatadi. Agar oldingi so'rovdan (xuddi shu OS thread'da) eski
# `company_id` contextvar'da qolib ketgan bo'lsa, `load_user()` joriy
# foydalanuvchini NOTO'G'RI kompaniya bilan filtrlab, uni "topolmay"
# kutilmagan chiqishga (logout) olib kelishi mumkin edi -- avval None
# qilib, keyin aniqlash bu xavfni bartaraf etadi.
@app.before_request
def _set_tenant_scope():
    # Fail-closed: avval yopiq holat (load_user o'zi `unscoped()` ishlatadi),
    # keyin foydalanuvchining kompaniyasi. Token teardown'da AYNAN oldingi
    # holatni qaytarish uchun saqlanadi.
    g._tenant_token = db.push_company_context(None)
    if current_user.is_authenticated:
        db.set_current_company_id(getattr(current_user, "company_id", None))


# ---------------------------------------------------------------------------
# Ko'p tillilik (2026-09, foydalanuvchi so'rovi: "сделай на русском, на
# узбекском и на всех"). 1-bosqichda faqat mijoz birinchi ko'radigan
# sahifalar (bosh sahifa, kirish, ro'yxatdan o'tish) edi; 2-bosqichda
# (ingliz tili + ichki CRM qobig'i + asosiy CRM sahifalari, `lang.py`ga
# qarang) HAR BIR sahifa uchun ishlaydi. `?lang=ru` bilan bir marta
# o'tilsa, tanlov cookie-sessiyada saqlanadi -- keyingi sahifalarda qayta
# ko'rsatish shart emas.
# ---------------------------------------------------------------------------
@app.before_request
def _set_language():
    requested = request.args.get("lang")
    if requested in lang_module.SUPPORTED_LANGS:
        flask_session["lang"] = requested
    g.lang = flask_session.get("lang", lang_module.DEFAULT_LANG)


def _lang_url(code: str) -> str:
    """Til almashtirgich havolasi: JORIY sahifaning URL'i (barcha query
    parametrlari -- filtr/sahifa/sana saqlanib qoladi) + `lang=<code>`.
    Oddiy `?lang=ru` bo'lsa, masalan /leads?status=new dagi filtr yo'qolib
    ketardi. Endpoint aniqlanmasa (404 va h.k.) oddiy `?lang=`ga qaytadi."""
    try:
        args = request.args.to_dict(flat=False)
        args["lang"] = [code]
        return url_for(request.endpoint, **(request.view_args or {}), **args)
    except Exception:
        return "?lang=" + code


# `t('key')` va dinamik qismli `t('leads.count', n=5)` -- ikkalasi ham.
app.jinja_env.globals["t"] = lambda key, **kw: lang_module.translate(key, getattr(g, "lang", lang_module.DEFAULT_LANG), **kw)
app.jinja_env.globals["current_lang"] = lambda: getattr(g, "lang", lang_module.DEFAULT_LANG)
app.jinja_env.globals["supported_langs"] = lang_module.SUPPORTED_LANGS
app.jinja_env.globals["lang_labels"] = lang_module.LANG_LABELS
app.jinja_env.globals["lang_url"] = _lang_url


@app.teardown_request
def _clear_tenant_scope(exception=None):
    token = g.pop("_tenant_token", None)
    if token is not None:
        db.pop_company_context(token)
    else:
        db.set_current_company_id(None)


def admin_required(fn):
    from functools import wraps

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated or current_user.role != "admin":
            flash("Bu sahifa faqat admin uchun.", "error")
            return redirect(url_for("dashboard"))
        return fn(*args, **kwargs)

    return wrapper


def _current_company():
    """Joriy so'rov davomida `current_user`ning kompaniyasini BIR MARTA
    yuklaydi (natija `flask.g`da keshlanadi) -- `module_required`,
    tarif-banner context processor va `/api/assistant` AI-gating'i bir xil
    so'rov ichida takroriy DB so'rovi yubormasligi uchun.

    2026-09, tariflar tizimi qo'shilganda kiritildi: har module_required
    chaqiruvi endi kompaniyaning `plan`ini ham bilishi kerak (masalan
    "sinov" tarifida "individual_check" yopiq), buni har safar alohida
    session ochib so'ramaslik uchun shu keshlash kerak bo'ldi."""
    if not current_user.is_authenticated:
        return None
    if not hasattr(g, "_company_cache"):
        company_id = getattr(current_user, "company_id", None)
        if company_id is None:
            g._company_cache = None
        else:
            session = get_session()
            try:
                with db.unscoped():
                    company = session.get(Company, company_id)
                if company is not None:
                    session.expunge(company)
                g._company_cache = company
            finally:
                session.close()
    return g._company_cache


def _company_meta_creds(company) -> tuple[str | None, str | None]:
    """Joriy kompaniyaning O'Z Meta (access_token, ad_account_id) juftini
    qaytaradi -- yoki hali ulanmagan bo'lsa `(None, None)`.

    MUHIM (2026-09, foydalanuvchi shikoyati -- "targeting ma'lumotlari
    boshqa loyihadan chiqib qolyapti", HAQIQIY topilgan sabab): `meta_api.py`
    ilgari HAR DOIM global ENV o'zgaruvchilardan (`META_ACCESS_TOKEN`/
    `META_AD_ACCOUNT_ID`) foydalanardi -- ya'ni QAYSI kompaniya kirmasin,
    Target/Dashboard sahifasi doim BITTA (sizning, Company #1) haqiqiy
    reklama hisobingizni ko'rsatardi. Yangi ro'yxatdan o'tgan mijoz o'zining
    HALI HECH narsa ulamagan bo'lsa ham, sizning haqiqiy xarajat/lead
    raqamlaringizni ko'rardi.

    Endi qat'iy qoida: FAQAT kompaniyaning O'ZI `/connect-accounts`
    orqali kiritgan `meta_access_token`+`meta_ad_account_id` bo'lsa,
    o'sha ishlatiladi. Aks holda HECH QANDAY Meta so'rovi YUBORILMAYDI
    (chaqiruvchi "ulanmagan" holatni ko'rsatishi kerak) -- global ENV'ga
    ORQAGA QAYTIB (fallback) BO'LMAYDI, aks holda xuddi shu leak
    takrorlanadi. (Company #1 buzilmaydi, chunki uning o'z
    `meta_access_token`/`meta_ad_account_id`si `ensure_default_company()`
    orqali ENV'dan ALLAQACHON DB'ga nusxalab qo'yilgan.)"""
    if company is None:
        return None, None
    token = company.get_meta_access_token()
    if token and company.meta_ad_account_id:
        return token, company.meta_ad_account_id
    return None, None


# 2026-12, egasi qarori: Replix reklamani boshqarmaydi (meta_api.ADS_MANAGEMENT_ENABLED).
# Reklama yaratish/yoqish/o'zgartirish sahifalari yopiladi va menyudan olinadi;
# Meta darajasidagi himoya (`meta_api._assert_ads_write_allowed`) baribir qoladi.
_ADS_MANAGEMENT_ENDPOINTS = {"settings_cpl", "resume_auto_paused_ad", "creative_target_create"}


def _is_ads_management_endpoint(endpoint: "str | None") -> bool:
    return bool(endpoint) and (endpoint.startswith("autopilot_") or endpoint in _ADS_MANAGEMENT_ENDPOINTS)


@app.before_request
def _block_ads_management_pages():
    if meta_api.ads_management_enabled() or not _is_ads_management_endpoint(request.endpoint):
        return None
    if not current_user.is_authenticated:
        return None  # kirmagan mehmonni `login_required` login sahifasiga yuboradi
    msg = lang_module.translate("common.ads_management_disabled", getattr(g, "lang", lang_module.DEFAULT_LANG))
    if request.path.startswith("/avtopilot/api/") or request.accept_mimetypes.best == "application/json" or request.is_json:
        return jsonify({"ok": False, "error": msg, "error_code": "ads_management_disabled"}), 403
    flash(msg, "info")
    return redirect(url_for("dashboard"))


app.jinja_env.globals["ads_management_enabled"] = meta_api.ads_management_enabled


def module_required(key: str):
    """Berilgan bo'lim (masalan "dashboard", "analytics") uchun kirish
    huquqini tekshiradi -- ADMIN uchun har doim ochiq, MENEJER uchun faqat
    admin `manager_edit` sahifasida shu bo'limni yoqib qo'ygan bo'lsa.

    2026-09 (tariflar tizimi, foydalanuvchi so'rovi -- "чтобы по компаниям
    тоже было заметно, в чём разница"): huquq ikki bosqichda tekshiriladi --
    avval menejerning O'ZIGA (yuqoridagidek), keyin ENDI kompaniyaning
    TARIFIGA ham (`plans.modules_for_plan`) -- masalan "sinov" tarifidagi
    kompaniyada admin ham "Individual tekshirish"ni OCHOLMAYDI, chunki bu
    bo'lim shu tarifda umuman yo'q (tarif farqi shunchaki ko'rinish emas,
    HAQIQIY cheklov)."""
    from functools import wraps

    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not permissions.has_module(current_user, key):
                flash(lang_module.translate("common.no_module_access_flash", g.lang), "error")
                return redirect(url_for("leads_list") if "leads" in getattr(current_user, "allowed_modules", []) else url_for("logout"))
            company = _current_company()
            if company is not None and key not in plans.modules_for_plan(company.plan):
                flash(
                    lang_module.translate(
                        "common.not_in_plan_flash", g.lang,
                        plan_name=plans.localized_plan(plans.get_plan(company.plan), g.lang).name,
                    ),
                    "error",
                )
                return redirect(url_for("pricing"))
            return fn(*args, **kwargs)

        return wrapper

    return decorator


def _has_module_for_plan(user, key: str) -> bool:
    """Shablonlar (`base.html` sidebar/subnav) uchun `has_module` global
    funksiyasi -- `permissions.has_module()` (menejer/admin ruxsati)ga
    QO'SHIMCHA kompaniya TARIFINI ham tekshiradi (`plans.modules_for_plan`),
    xuddi `module_required()` dekoratoridagi ikki bosqichli tekshiruv kabi.

    2026-09, tariflar qayta ko'rib chiqilganda TOPILGAN NUQSON tuzatildi:
    ilgari sidebar FAQAT `permissions.has_module()`dan foydalanardi -- bu
    ADMIN uchun tarifdan qat'iy nazar har doim True qaytaradi. Natijada
    masalan "sinov" tarifidagi admin sidebar'da "Raqobatchilar"/"Lid
    tahlili" havolalarini KO'RARDI, lekin bosganda `module_required()`
    ularni /tariflar'ga uloqtirardi -- "o'lik" (ishlamaydigan) havola.
    Endi sidebar HAM xuddi marshrut kabi tarifni hisobga oladi, shu
    sabab foydalanuvchi tarifida YO'Q bo'lim umuman ko'rinmaydi."""
    if not permissions.has_module(user, key):
        return False
    company = _current_company()
    if company is None:
        return True
    return key in plans.modules_for_plan(company.plan)


app.jinja_env.globals["has_module"] = _has_module_for_plan
app.jinja_env.globals["get_plan"] = plans.get_plan
app.jinja_env.globals["current_year"] = lambda: dt.datetime.utcnow().year

# 2026-09, foydalanuvchi shikoyati: CSS'ga (style.css) yangi qoidalar
# qo'shilgandan keyin ham sahifa ESKI (buzilgan) ko'rinishda qolaverdi --
# sabab yuqoridagi 7 kunlik statik-fayl keshi (`SEND_FILE_MAX_AGE_DEFAULT`):
# fayl NOMI o'zgarmagani uchun brauzer eski nusxani ishlatishda davom etadi.
# Endi statik fayl havolasiga uning mtime'iga asoslangan `?v=` qo'shiladi --
# fayl mazmuni o'zgarganda URL ham o'zgaradi, shu bilan brauzer 7 kun
# kutmasdan avtomatik yangisini yuklaydi (keshlash tezligi saqlanadi).
_STATIC_DIR = os.path.join(app.root_path, "static")


def _asset_v(filename: str) -> str:
    try:
        return str(int(os.path.getmtime(os.path.join(_STATIC_DIR, filename))))
    except OSError:
        return "0"


app.jinja_env.globals["asset_v"] = _asset_v
# 2026-09, foydalanuvchi so'rovi ("Google qidiruvda birinchi chiqishi
# kerak... Google'ni ham qo'shish kerak"): Google Search Console orqali
# domenni tasdiqlash uchun kerak bo'ladigan meta-teg. Qiymatni Search
# Console'dan olib (https://search.google.com/search-console -> Domain
# emas "URL prefix" usuli -> "HTML tag" varianti) Render'ga
# `GOOGLE_SITE_VERIFICATION` muhit o'zgaruvchisi sifatida qo'shing --
# bo'sh bo'lsa teg umuman chiqmaydi (xato bermaydi).
app.jinja_env.globals["google_site_verification"] = os.environ.get("GOOGLE_SITE_VERIFICATION", "")
# 2026-09, foydalanuvchi so'rovi ("repliks desam chiqib kelmayapti"):
# Yandex ham O'zbekistonda ishlatiladi va Yandex.Webmaster'ning o'z
# tasdiqlash tegi bor (Google'nikidan alohida). Qiymatni
# https://webmaster.yandex.com -> Verification -> "Meta tag" usulidan
# olib `YANDEX_SITE_VERIFICATION` muhit o'zgaruvchisi sifatida qo'shing.
app.jinja_env.globals["yandex_site_verification"] = os.environ.get("YANDEX_SITE_VERIFICATION", "")


def _format_som(value) -> str:
    """Pul miqdorini "4 000 000 so'm" ko'rinishida formatlaydi (KPI/bonus va
    sotuv summalari SO'M da -- Meta reklama xarajati/CPL esa hisob valyutasi
    bo'yicha $ da qoladi, bular ikki xil narsa)."""
    try:
        n = float(value or 0)
    except (TypeError, ValueError):
        return str(value)
    sign = "-" if n < 0 else ""
    return f"{sign}{abs(n):,.0f}".replace(",", " ") + " so'm"


app.jinja_env.filters["som"] = _format_som


def _format_competitor_summary(text) -> Markup:
    """Raqobatchi AI-tahlili matnini (`competitor_analytics.py`dagi
    `SYSTEM_PROMPT_SINGLE` ANIQ "## Taklif"/"## Taxminiy auditoriya ..."
    sarlavhalari bilan qaytaradi) HTML'ga aylantiradi -- 2026-09, vizual
    audit: ilgari xom "## Taklif" kabi markdown belgilari o'zgarishsiz
    ekranga chiqib ketardi (chiroyli emas). Endi shu ikkita sarlavha
    alohida, ajratilgan bo'lim sifatida ko'rsatiladi. Eski/xatolik-fallback
    matnlar (sarlavhasiz, masalan "Hozircha faol reklama topilmagan.")
    ham xavfsiz, oddiy paragraf sifatida ko'rsatiladi.

    XAVFSIZLIK: matn AI tomonidan RAQOBATCHINING reklama matnidan
    (potentsial ishonchsiz manba) sintez qilingani uchun, HAR DOIM avval
    to'liq HTML-escape qilinadi -- faqat shundan KEYIN bizning o'zimiz
    qo'shadigan <div>/<p>/<br> teglari (xom matnning bir qismi emas)
    qo'shiladi, shuning uchun matn ichida tasodifan `<script>` va h.k.
    bo'lsa ham xavfsiz oddiy matn sifatida chiqadi."""
    if not text:
        return Markup("")
    parts = []
    for para in str(text).split("\n\n"):
        para = para.strip("\n")
        if not para:
            continue
        lines = para.split("\n")
        first = lines[0]
        if first.startswith("## "):
            heading = html_stdlib.escape(first[3:].strip())
            body = "<br>".join(html_stdlib.escape(l) for l in lines[1:])
            parts.append(f'<div class="cp-ai-section"><div class="cp-ai-section-h">{heading}</div>{body}</div>')
        else:
            body = "<br>".join(html_stdlib.escape(l) for l in lines)
            parts.append(f'<p class="cp-ai-p">{body}</p>')
    return Markup("".join(parts))


app.jinja_env.filters["cp_summary"] = _format_competitor_summary


# ---------------------------------------------------------------------------
# Telegram yordamchi funksiyalar
# ---------------------------------------------------------------------------

def _migrate_telegram_chat_id(old_chat_id, new_chat_id) -> None:
    """Guruh supergroup'ga aylanganda Telegram yangi chat ID beradi --
    kompaniyaning guruh/vazifalar guruhi ID'si avtomatik yangilanadi."""
    session = get_session()
    try:
        with db.unscoped():
            for column in (Company.telegram_group_id, Company.tasks_group_id):
                session.query(Company).filter(column == str(old_chat_id)).update(
                    {column: str(new_chat_id)}, synchronize_session=False,
                )
            session.commit()
        logger.warning("Telegram guruh ID ko'chirildi: %s -> %s", old_chat_id, new_chat_id)
    except Exception:
        logger.exception("Telegram guruh ID'ni ko'chirib bo'lmadi (%s -> %s)", old_chat_id, new_chat_id)
    finally:
        session.close()


def tg_send(chat_id: int, text: str) -> None:
    import requests
    text = text if isinstance(text, str) else str(text or "")
    if not text.strip():
        text = "(bo'sh javob)"  # Telegram bo'sh matnni rad etadi -- foydalanuvchi jim qolmasin
    for i in range(0, len(text), 4000):
        chunk = text[i:i + 4000]
        try:
            r = requests.post(f"{TELEGRAM_API}/sendMessage", json={"chat_id": chat_id, "text": chunk}, timeout=20)
            body = r.json() if r is not None else {}
            if isinstance(body, dict) and not body.get("ok", True):
                new_id = (body.get("parameters") or {}).get("migrate_to_chat_id")
                if new_id:
                    _migrate_telegram_chat_id(chat_id, new_id)
                    chat_id = new_id
                    requests.post(f"{TELEGRAM_API}/sendMessage", json={"chat_id": chat_id, "text": chunk}, timeout=20)
                else:
                    logger.warning("Telegram xabarni qabul qilmadi (chat_id=%s): %s", chat_id, body.get("description"))
        except Exception as e:
            # `logger.exception` ishlatilmaydi -- xato matnida bot TOKENli URL bo'lishi mumkin.
            logger.error("Telegramga xabar yuborishda xatolik (chat_id=%s): %s", chat_id, type(e).__name__)


def tg_send_document(chat_id: int, filename: str, file_bytes: bytes, caption: str = "") -> bool:
    import requests
    try:
        r = requests.post(
            f"{TELEGRAM_API}/sendDocument",
            data={"chat_id": chat_id, "caption": caption[:1024]},
            files={"document": (filename, file_bytes, "application/pdf")},
            timeout=55,
        )
        return bool(r.json().get("ok"))
    except Exception:
        logger.exception("Hujjat yuborishda xatolik")
        return False


def tg_send_checked(chat_id: int, text: str) -> dict:
    """`tg_send()`dan farqli o'laroq -- natijani (Telegram'ning o'zi qaytargan
    `ok` maydoni bilan) chaqiruvchiga qaytaradi, xatoni yutib yubormaydi.
    2026-09, "Telegram guruhni tekshirish" (Test) tugmasi uchun -- guruh ID
    noto'g'ri yoki bot guruhga qo'shilmagan bo'lsa, foydalanuvchi buni ANIQ
    ko'rishi kerak, `tg_send()`ning "jim yutib yuborish" xatti-harakati bu
    yerga to'g'ri kelmaydi."""
    import requests
    if not TELEGRAM_TOKEN:
        return {"ok": False, "error": "TELEGRAM_BOT_TOKEN server tomonida sozlanmagan."}
    try:
        r = requests.post(f"{TELEGRAM_API}/sendMessage", json={"chat_id": chat_id, "text": text}, timeout=20)
        body = r.json()
        if body.get("ok"):
            return {"ok": True, "error": None}
        return {"ok": False, "error": body.get("description", str(body))}
    except Exception as e:
        logger.exception("Telegram guruhini tekshirishda xatolik")
        # XAVFSIZLIK (2026-09 audit, item 11): xom `requests` xatosi (masalan
        # tarmoq/proxy) matnida to'liq so'ralgan URL -- shu bilan birga
        # `TELEGRAM_API`dagi bot TOKEN ham -- bo'lishi mumkin. `safe_error_message`
        # Meta'ga xos bo'lmasa ham, HAR QANDAY xato uchun xavfsiz umumiy xabar
        # qaytaradi (faqat haqiqiy `MetaAPIError`da tozalangan xabarni ochadi).
        return {"ok": False, "error": meta_api.safe_error_message(e)}


def tg_send_tracked(chat_id: int, text: str) -> dict:
    """`tg_send_checked()` bilan BIR XIL tuzilish, lekin ustiga yuborilgan
    xabarning `message_id`sini ham qaytaradi -- 2026-09, "AI-yordamchi
    javobsiz savoliga javob-relesi" ishi: platforma egasiga ketgan
    ogohlantirish xabarining `message_id`si `AssistantUnanswered.
    notify_message_id`ga yozib qo'yiladi, shunda u shu xabarga REPLY
    qilganda webhook qaysi savol haqida ekanini topa oladi.

    Alohida funksiya sifatida qo'shildi (`tg_send_checked`ning o'zi
    o'zgartirilmadi) -- boshqa chaqiruvchi joylar uning aynan hozirgi
    `{"ok", "error"}` shaklidagi natijasiga tayanadi."""
    import requests
    if not TELEGRAM_TOKEN:
        return {"ok": False, "message_id": None, "error": "TELEGRAM_BOT_TOKEN server tomonida sozlanmagan."}
    try:
        r = requests.post(f"{TELEGRAM_API}/sendMessage", json={"chat_id": chat_id, "text": text}, timeout=20)
        body = r.json()
        if body.get("ok"):
            return {"ok": True, "message_id": (body.get("result") or {}).get("message_id"), "error": None}
        return {"ok": False, "message_id": None, "error": body.get("description", str(body))}
    except Exception as e:
        logger.exception("Telegramga tracked xabar yuborishda xatolik")
        return {"ok": False, "message_id": None, "error": meta_api.safe_error_message(e)}


_OWNER_ONLY_COMMANDS = {"/status", "/analyze", "/pause", "/resume"}
_BOT_IDENTITY_CACHE: dict = {}


def _get_bot_identity() -> dict:
    """Bot'ning o'z Telegram ID/username'ini (`getMe`) BIR MARTA olib,
    xotirada keshlaydi -- guruh chatida "bot murojaat qilindimi" tekshiruvi
    (mention/reply) uchun kerak."""
    if _BOT_IDENTITY_CACHE:
        return _BOT_IDENTITY_CACHE
    import requests
    try:
        r = requests.get(f"{TELEGRAM_API}/getMe", timeout=10)
        data = r.json()
        if data.get("ok"):
            _BOT_IDENTITY_CACHE["id"] = data["result"].get("id")
            _BOT_IDENTITY_CACHE["username"] = (data["result"].get("username") or "").lower()
    except Exception:
        logger.exception("Bot identifikatorini (getMe) olishda xatolik")
    return _BOT_IDENTITY_CACHE


def _is_bot_addressed(message: dict) -> bool:
    """2026-09, foydalanuvchi shikoyati: "qo'shimcha guruhda oddiy
    gaplashganda bot o'ziga olvurmasin, faqat murojaat qilinsa yozsin,
    token ketmasin". Guruh chatida bot FAQAT unga to'g'ridan-to'g'ri
    murojaat qilinganda (@username mention yoki uning O'Z xabariga reply)
    javob berishi kerak -- aks holda guruhdagi HAR bir oddiy xabar
    `orchestrator.classify_intent()` (LLM) chaqirig'ini ishga tushirib,
    keraksiz token sarflardi (aynan shu sabab "balans tugadi" xatosi
    chiqqan edi)."""
    identity = _get_bot_identity()
    reply_to = message.get("reply_to_message")
    if reply_to and identity.get("id") and reply_to.get("from", {}).get("id") == identity["id"]:
        return True
    bot_username = identity.get("username")
    if bot_username:
        text = message.get("text") or ""
        for ent in message.get("entities") or []:
            if ent.get("type") == "mention":
                # Telegram offset'lari UTF-16 birliklarida (emoji 2 birlik).
                raw16 = text.encode("utf-16-le")
                mention_text = raw16[ent["offset"] * 2:(ent["offset"] + ent["length"]) * 2].decode("utf-16-le", errors="ignore")
                if mention_text.lstrip("@").lower() == bot_username:
                    return True
    return False


def _is_owner_telegram_chat(chat_id: int) -> bool:
    """2026-09, XAVFSIZLIK TUZATISHI (foydalanuvchi shikoyati: "bot hisobot
    tashiyotganda adashtirib yuboryapti -- boshqa kompaniyaga [platforma
    egasining] hisobotini tashiyapti"): `handle_free_text` (AI suhbat --
    "Targetolog" assistenti) va `/status`,`/analyze`,`/pause`,`/resume`
    buyruqlari FAQAT platforma egasining GLOBAL (ENV) Meta hisobi ustida
    ishlaydi -- ular hech qachon company-scoped bo'lmagan. Endi HAR BIR
    kompaniyaning O'Z Telegram guruhi bo'lgani (va o'sha guruh a'zolari ham
    botga yozishi mumkinligi) sababli, bu tekshiruv bo'lmasa istalgan
    kompaniyaning guruh a'zosi botdan platforma egasining haqiqiy reklama
    hisobotini so'rab olishi yoki hatto uning reklamasini pauza/ishga
    tushirishi mumkin edi. Shu sabab bu funksiyalar endi FAQAT: (a) ENV'da
    sozlangan platforma egasining o'z guruhlari, yoki (b) standart
    (platforma egasi) kompaniyaga tegishli, `telegram_user_id`si shu
    chat'ga mos menejer -- uchun ishlaydi. Boshqa har qanday chat (shu
    jumladan istalgan mijoz-kompaniyaning O'Z `telegram_group_id`si) rad
    etiladi."""
    for env_name in ("TELEGRAM_AGENTS_GROUP_ID", "TELEGRAM_REPORT_GROUP_ID"):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            try:
                if int(raw) == chat_id:
                    return True
            except ValueError:
                pass
    session = get_session()
    try:
        with db.unscoped():
            manager = session.query(Manager).filter_by(telegram_user_id=str(chat_id), is_active=True).first()
        # Faqat egasi kompaniyasining FAOL ADMINI -- oddiy menejer yoki
        # o'chirilgan xodim reklamani pauza/yoqish huquqini olmasin.
        return bool(manager and manager.role == "admin" and manager.company_id == db.get_default_company_id())
    finally:
        session.close()


def _conv_key(chat_id: int) -> str:
    return f"conv:{chat_id}"


def get_history(chat_id: int) -> list[dict]:
    return kv_store.get_json(_conv_key(chat_id), default=[])


def save_history(chat_id: int, history: list[dict]) -> None:
    kv_store.set_json(_conv_key(chat_id), history[-10:])


def _daily_report_targets() -> list[int]:
    targets = []
    for env_name in ("TELEGRAM_AGENTS_GROUP_ID", "TELEGRAM_REPORT_GROUP_ID"):
        raw = os.environ.get(env_name)
        if raw:
            try:
                targets.append(int(raw))
            except ValueError:
                logger.warning("%s noto'g'ri formatda: %r", env_name, raw)
    if targets:
        return targets
    chat_id = budget_tracker.get_notify_chat_id()
    return [chat_id] if chat_id is not None else []


WELCOME_TEXT = (
    "\U0001F44B Salom! Men — Replix, sizning shaxsiy Targetolog AI-agentingizman.\n\n"
    "\U0001F4AC Oddiy odam bilan gaplashgandek yozavering. Masalan:\n"
    "• \"IELTS kursi uchun yangi target yo'q, kunlik $20, Toshkent\"\n"
    "• \"AB | Traffic | IG reklamani to'xtat\"\n"
    "• \"hisobim qanday ketyapti\"\n\n"
    "\U0001F501 Takrorlanuvchi buyruq ham bera olasiz:\n"
    "\"AB | Traffic | IG ni har kuni 22:00 dan 08:00 gacha o'chirib tur\" — "
    "shunday deysiz, keyin buni har kuni o'zim eslab, avtomatik bajarib "
    "boraman (qayta buyruq berishingiz shart emas).\n"
    "\U0001F4CB Ro'yxat: /vazifalar   ❌ Bekor qilish: /vazifa_off <ID>\n\n"
    "\U0001F551 Har kuni soat 09:00 da o'zim hisobot yuboraman, kerak bo'lsa "
    "byudjet/on-off qarorlarini o'zim qabul qilaman.\n\n"
    "\U0001F310 Boshqaruv paneli: https://replix.uz"
)


def _run_heavy_in_background(chat_id: int, user_text: str, history_text: str, verdict: str) -> None:
    """Render DOIMIY jarayon bo'lgani uchun (Vercel'dagi kabi serverless
    timeout yo'q), OG'IR (ACTION/ANALYSIS) buyruqlarni oddiy fon THREAD'da
    bajaramiz -- Vercel versiyasidagi murakkab "o'zimizga ichki HTTP so'rov
    yuborish" hiylasi butunlay keraksiz bo'lib qoladi."""
    try:
        result = orchestrator.execute_intent(verdict, user_text, history_text, chat_id)
    except Exception as e:
        logger.exception("Fon ishida xatolik")
        tg_send(chat_id, orchestrator.friendly_error_message(e))
        return
    if result is None:
        result = "Tushunmadim, aniqroq yozib qayta yuboring."
    history = get_history(chat_id)
    history.append({"role": "assistant", "content": result})
    save_history(chat_id, history)
    kv_store.set_json(f"last_report:{chat_id}", result)
    tg_send(chat_id, result)


_NOT_OWNER_TEXT = (
    "⚠️ Bu funksiya (erkin suhbat/AI-yordamchi) faqat platforma "
    "egasining o'z hisobi uchun ishlaydi. Sizning kompaniyangiz uchun "
    "boshqa buyruqlardan (/vazifalar, /id, /groupid) foydalanishingiz mumkin."
)


# 2026-09, foydalanuvchi so'rovi ("bot boshqala yozsa registratsiya qiling
# va ozingizni qoshing dib qadamma qadam harbir bosqichni chuntirsin webga
# link bersin"): AVVAL, hali HECH QANDAY kompaniyaga (yoki platforma
# egasiga) bog'lanmagan "yot" chat/guruh `/vazifalar` yozganda -- pastdagi
# JONLI BUG TUZATISHI izohiga qarang -- `orchestrator._company_id_for_chat()`
# noma'lum chat uchun STANDART (platforma egasining haqiqiy) kompaniyaga
# tushib qolardi, ya'ni begona odam platforma egasining haqiqiy target
# vazifalari/hisobot vaqtlarini ko'rishi MUMKIN edi. Endi bunday "yot" chat
# aniqlanadi (`_is_registered_chat()`) va unga o'rniga ANIQ, qadam-baqadam
# ro'yxatdan o'tish yo'riqnomasi (veb-havola bilan) yuboriladi.
_REGISTER_HELP_TEXT = (
    "\U0001F44B Salom! Men — Replix'ning Telegram boti.\n\n"
    "Sizning kompaniyangiz (yoki shaxsiy hisobingiz) hali tizimga ulanmagan "
    "-- shu sabab hozircha sizga hech qanday hisobot/buyruq ko'rsata olmayman.\n\n"
    "Ro'yxatdan o'tish uchun:\n"
    "1️⃣ https://replix.uz/signup havolasiga o'ting va kompaniyangiz "
    "uchun bepul (yoki tarifli) hisob oching.\n"
    "2️⃣ Kirgandan so'ng, \"Menejerlar\" bo'limidan o'zingizni "
    "(yoki xodimingizni) admin sifatida qo'shing.\n"
    "3️⃣ Shu yerga (botga) /id deb yozing -- chiqqan raqamni "
    "menejer profilingizdagi \"Telegram ID\" maydoniga kiriting -- shundan "
    "keyin shaxsiy eslatmalar shu chatga keladi.\n"
    "4️⃣ Agar bu GURUH bo'lsa -- /groupid deb yozing, chiqqan "
    "raqamni \"Akkauntlarni ulash\" sahifasidagi \"Telegram guruh ID\" "
    "maydoniga kiriting -- shundan keyin kompaniyangizning hisobot/"
    "ogohlantirishlari shu guruhga keladi.\n\n"
    "Savol bo'lsa, https://replix.uz saytidagi aloqa formasi orqali yozing."
)

# Kompaniyaga/menejerga ALLAQACHON ulangan (lekin platforma egasi
# bo'lmagan) chat uchun -- to'liq ro'yxatdan o'tish yo'riqnomasi shart
# emas, faqat mavjud buyruqlar eslatiladi.
_REGISTERED_MEMBER_WELCOME_TEXT = (
    "\U0001F44B Salom! Men — Replix'ning Telegram boti.\n\n"
    "\U0001F4CB Mavjud buyruqlar:\n"
    "• /vazifalar — kompaniyangizning faol doimiy vazifalari/hisobot vaqtlari\n"
    "• /vazifa_off <ID> — birini bekor qilish\n"
    "• /id — shaxsiy Telegram ID'ingizni ko'rish\n"
    "• /groupid — shu guruhning Telegram ID'sini ko'rish\n\n"
    "\U0001F310 Boshqaruv paneli: https://replix.uz"
)


def _telegram_chat_scoped(fn):
    """Telegram ishlovchilarini (buyruq/erkin matn) chat egasi kompaniyasi
    kontekstida bajaradi -- agar chaqiruvchi (webhook) kontekstni hali
    o'rnatmagan bo'lsa. Fail-closed tenant rejimi uchun himoya qatlami."""
    from functools import wraps

    @wraps(fn)
    def wrapper(chat_id, *args, **kwargs):
        if db.get_current_company_id() is not None or db.is_unscoped():
            return fn(chat_id, *args, **kwargs)
        with db.scoped_as(_telegram_chat_company_id(chat_id)):
            return fn(chat_id, *args, **kwargs)

    return wrapper


def _resolve_telegram_company(chat_id: int) -> "tuple[Company | None, Manager | None]":
    """2026-09, foydalanuvchi so'rovi ("har company ownerga openai
    tirkab qoyamiz keyin ... shunda ozini kompaniyasidan royhatdan otgan
    company yordamchisi kelib turadi"): shu chat ALLAQACHON biror
    (platforma egasidan BOSHQA) kompaniyaga ulanganmi -- guruh
    (`Company.telegram_group_id`) yoki shaxsiy (`Manager.telegram_user_id`)
    orqali. Topilsa o'sha `Company` (va agar shaxsiy chat bo'lsa -- aniq
    `Manager`) qaytariladi, aks holda `(None, None)`. `handle_free_text`
    shundan foydalanib, "egasi emas" degan qisqa rad javobi o'rniga
    O'SHA kompaniyaning O'Z ma'lumotlariga asoslangan AI javobini beradi
    (pastga, `_handle_company_free_text`ga qarang) -- lekin HECH QACHON
    reklama boshqaruvi (pauza/resume/target yaratish)ga yo'l ochmaydi,
    bu FAQAT platforma egasiga tegishli bo'lib qolaveradi."""
    session = get_session()
    try:
        with db.unscoped():
            company = session.query(Company).filter_by(telegram_group_id=str(chat_id)).first()
            if company is not None:
                return company, None
            manager = session.query(Manager).filter_by(telegram_user_id=str(chat_id), is_active=True).first()
            if manager is not None:
                company = session.query(Company).filter_by(id=manager.company_id).first()
                return company, manager
        return None, None
    finally:
        session.close()


def _company_ai_snapshot(company_id: int) -> str:
    """Kompaniyaga xos Telegram AI-yordamchisi uchun "bugungi holat"
    qisqacha ma'lumoti. Tenant-scope'ni O'ZI (`db.scoped_as`) o'rnatadi --
    chaqiruvchi tashqarida qayta o'rab qo'yishi SHART EMAS (ataylab shunday:
    caller buni unutib qo'ysa, boshqa kompaniyaning ma'lumoti sizib chiqishi
    mumkin edi -- xavfsizroq bo'lishi uchun funksiyaning o'ziga joylashtirildi).
    Ataylab ODDIY tutilgan (faqat Lead/Sale sanoqlari) --
    `_build_dashboard_overview()` kabi to'liq dashboard hisob-kitobi
    `current_user`ga bog'liq (web-so'rov konteksti talab qiladi), Telegram
    webhook esa login qilingan foydalanuvchisiz ishlaydi, shu sabab bu
    yerga qo'shilmadi."""
    session = get_session()
    try:
        with db.scoped_as(company_id):
            now = dt.datetime.utcnow()
            today_start = dt.datetime(now.year, now.month, now.day)
            week_start = today_start - dt.timedelta(days=today_start.weekday())
            month_start = dt.datetime(now.year, now.month, 1)

            leads_today = session.query(Lead).filter(Lead.created_at >= today_start).count()
            leads_week = session.query(Lead).filter(Lead.created_at >= week_start).count()
            leads_total = session.query(Lead).count()

            sales_month = (
                session.query(Sale)
                .filter(
                    Sale.is_returned == False,  # noqa: E712
                    Sale.sold_at >= month_start,
                    Sale.amount >= kpi_bonus.get_min_sale_amount(company_id=company_id),
                )
                .all()
            )
            sales_count_month = len(sales_month)
            turnover_month = sum(s.amount for s in sales_month)

            return (
                f"- Bugun tushgan yangi lidlar: {leads_today}\n"
                f"- Shu hafta (dushanbadan) tushgan yangi lidlar: {leads_week}\n"
                f"- Jami lidlar (CRM'da, barcha vaqt): {leads_total}\n"
                f"- Shu oy sotuvlar soni: {sales_count_month} ta, oborot: {turnover_month:,.0f} so'm\n"
            )
    finally:
        session.close()


def _handle_company_free_text(chat_id: int, company: Company, user_text: str) -> None:
    """`handle_free_text`dan chaqiriladi -- kompaniyaga (platforma egasi
    EMAS) tegishli, ALLAQACHON ro'yxatdan o'tgan Telegram chat uchun.
    Web'dagi "Ichki AI-yordamchi" (`/api/assistant`) bilan bir xil
    shaxs/bilim bazasi (`_web_assistant_system_prompt()`) ishlatiladi,
    ustiga O'SHA kompaniyaning jonli qisqacha statistikasi qo'shiladi --
    shunda AI "bugun necha lead keldi" kabi savollarga ham chin
    ma'lumot bilan javob beradi, umumiy KNOWLEDGE_BASE'dan taxmin
    qilmaydi. ACTION/ANALYSIS/BUDGET intentlar (target yaratish/pauza/
    resume) BU YERDA UMUMAN ishlatilmaydi -- faqat o'qish uchun savol-
    javob, xuddi web'dagi menejer rejimi kabi."""
    if not plans.ai_enabled_for_plan(company.plan):
        tg_send(
            chat_id,
            "AI-yordamchi sizning tarifingizda mavjud emas. "
            "\"Biznes\" yoki \"Ekspert\" tarifiga o'ting -- tafsilotlar uchun "
            "https://replix.uz/tariflar",
        )
        return

    history = get_history(chat_id)
    history.append({"role": "user", "content": user_text})

    try:
        snapshot = _company_ai_snapshot(company.id)
        prompt = (
            f"{_web_assistant_system_prompt(company)}\n\n---\n\n"
            f"# \"{company.name}\" kompaniyasining bugungi qisqacha holati\n\n{snapshot}\n"
            "Faqat shu kompaniyaga oid savollarga javob ber. Reklama "
            "hisobini boshqarish (target yoqish/o'chirish/pauza) BU "
            "YERDAN mumkin emas -- bunday so'rov kelsa, buni saytdagi "
            "\"Target\" bo'limidan qilish kerakligini ayt."
        )
        answer = orchestrator.call_light_chat(prompt, history, max_tokens=800)
    except Exception as e:
        logger.exception("Kompaniya AI-yordamchisi xatosi (company_id=%s)", company.id)
        answer = orchestrator.friendly_error_message(e)

    unanswered = False
    if answer and "[[UNANSWERED]]" in answer:
        unanswered = True
        answer = answer.replace("[[UNANSWERED]]", "").strip()

    history.append({"role": "assistant", "content": answer})
    save_history(chat_id, history)
    tg_send(chat_id, answer)

    if unanswered:
        session = get_session()
        try:
            row = AssistantUnanswered(
                company_id=company.id, manager_id=None, manager_name="Telegram",
                question=user_text[:2000],
                origin="telegram", chat_id=str(chat_id),
            )
            session.add(row)
            session.commit()

            # 2026-09 TUZATISH ("javob-relesi" ishi paytida aniqlandi):
            # ILGARI bu yerda savol FAQAT bazaga yozilardi -- platforma
            # egasiga HECH QANDAY Telegram ogohlantirishi ketmasdi (faqat
            # web yo'li -- `_log_unanswered_question` -- xabar yuborardi).
            # Bu javob-relesini FOYDASIZ qilardi (javob berish uchun
            # REPLY qilinadigan xabarning O'ZI yo'q edi). Endi xuddi web
            # yo'lidagi bilan bir xil uslubdagi xabar, `_daily_report_
            # targets()`ning barcha nishonlariga, `tg_send_tracked()`
            # orqali yuboriladi -- birinchi muvaffaqiyatli yuborilgan
            # xabarning `message_id`si qatorga saqlanadi.
            try:
                text = (
                    "\U0001F914 AI-yordamchi javob topolmadi (Telegram)\n"
                    f"Kompaniya: {company.name}\n"
                    "Kim so'radi: Telegram (kompaniya chati)\n"
                    f"Savol: {user_text[:500]}\n\n"
                    "↩️ Javob berish uchun shu xabarga REPLY qilib yozing -- javobingiz avtomatik shu chatga yetkaziladi."
                )
                tracked_saved = False
                for target_chat_id in _daily_report_targets():
                    if not tracked_saved:
                        result = tg_send_tracked(target_chat_id, text)
                        if result.get("ok") and result.get("message_id"):
                            row.notify_chat_id = str(target_chat_id)
                            row.notify_message_id = result["message_id"]
                            session.commit()
                            tracked_saved = True
                    else:
                        tg_send(target_chat_id, text)
            except Exception:
                logger.exception("Telegram AI: javobsiz savol haqida ogohlantirish yuborishda xatolik")
        except Exception:
            logger.exception("Telegram AI: javobsiz savolni yozishda xatolik")
            session.rollback()
        finally:
            session.close()


def _is_registered_chat(chat_id: int) -> bool:
    """Bu chat/guruh ALLAQACHON biror kompaniyaga (yoki platforma egasiga)
    bog'langanmi: (a) platforma egasining o'z chat/guruhi
    (`_is_owner_telegram_chat`), (b) biror `Company.telegram_group_id`
    shu chatga teng, yoki (c) biror `Manager.telegram_user_id` shu chatga
    teng. Uchalasi ham bo'lmasa -- bu "yot" (hali ro'yxatdan o'tmagan)
    chat, va unga haqiqiy biznes ma'lumot (masalan `/vazifalar`)
    KO'RSATILMASLIGI kerak (pastdagi JONLI BUG TUZATISHIga qarang)."""
    if _is_owner_telegram_chat(chat_id):
        return True
    session = get_session()
    try:
        with db.unscoped():
            if session.query(Company).filter_by(telegram_group_id=str(chat_id)).first():
                return True
            if session.query(Manager).filter_by(telegram_user_id=str(chat_id), is_active=True).first():
                return True
        return False
    finally:
        session.close()


TG_AI_DAILY_LIMIT_PER_CHAT = int(os.environ.get("TG_AI_DAILY_LIMIT_PER_CHAT", "150"))


def _tg_ai_quota_ok(chat_id: int) -> bool:
    """Mijoz-kompaniya chati uchun kunlik AI so'rov limiti (spam/ortiqcha
    xarajatdan himoya). Hisoblagich kv'da, kun bo'yicha."""
    key = f"tg_ai_quota:{chat_id}:{dt.datetime.utcnow().date().isoformat()}"
    try:
        used = int(kv_store.get_json(key, default=0) or 0)
        if used >= TG_AI_DAILY_LIMIT_PER_CHAT:
            return False
        kv_store.set_json(key, used + 1)
    except Exception:
        logger.exception("AI kvota hisoblagichi xatosi (chat_id=%s)", chat_id)
    return True


@_telegram_chat_scoped
def handle_free_text(chat_id: int, user_text: str) -> None:
    # 2026-09, XAVFSIZLIK TUZATISHI: bu yerdagi butun mantiq (classify_intent,
    # execute_intent, oylik hisobot, /pause va /resume'ga olib boradigan
    # ACTION intentlar) FAQAT platforma egasining GLOBAL (ENV orqali
    # sozlangan) Meta hisobi ustida ishlaydi -- bu yerda "qaysi kompaniya"
    # degan tushuncha UMUMAN yo'q. Endi har bir kompaniyaning o'z Telegram
    # guruhi bo'lgani sababli, agar bu tekshiruv bo'lmasa, BOSHQA kompaniya
    # guruhidagi har qanday a'zo egasining haqiqiy biznes hisobotini/
    # ma'lumotlarini ko'rishi yoki hatto uning reklamalarini pauza/resume
    # qilishi mumkin bo'lib qolar edi. Shu uchun bu yerga chiqishdan oldin
    # chat egasi platforma egasi ekanligi tasdiqlanadi.
    if not _is_owner_telegram_chat(chat_id):
        # 2026-09, foydalanuvchi so'rovi ("har kompaniyaga o'z AI-
        # yordamchisi"): ILGARI bu yerda platforma egasi bo'lmagan HAR
        # QANDAY chat (hatto to'liq ro'yxatdan o'tgan, AI tarifi bor
        # kompaniya bo'lsa ham) doim `_NOT_OWNER_TEXT` bilan rad
        # etilardi. Endi: (a) chat ALLAQACHON biror kompaniyaga ulangan
        # bo'lsa -- o'sha kompaniyaning O'Z ma'lumotlariga asoslangan AI
        # javobi beriladi (`_handle_company_free_text`, tarifda AI
        # yo'q bo'lsa -- ichida upgrade taklifi bilan rad etadi); (b)
        # hali HECH QAYSI kompaniyaga ulanmagan ("yot") chatga -- avvalgidek
        # ANIQ ro'yxatdan o'tish yo'riqnomasi (havola bilan) ko'rsatiladi.
        # Ikkalasida ham reklama boshqaruvi (pauza/resume/target yaratish)
        # ishlamaydi -- bu FAQAT platforma egasiga tegishli bo'lib qoladi
        # (yuqoridagi XAVFSIZLIK TUZATISHI izohi).
        company, _manager = _resolve_telegram_company(chat_id)
        if company is not None:
            if company.id != db.get_default_company_id() and not company.is_paid_up():
                tg_send(chat_id, "🔒 Obuna muddati tugagan yoki kompaniya to'xtatilgan. "
                                 "AI-yordamchidan foydalanish uchun replix.uz kabinetida to'lovni yangilang.")
                return
            if not _tg_ai_quota_ok(chat_id):
                tg_send(chat_id, "⏳ Bugungi AI savollar limiti tugadi. Ertaga davom ettiramiz -- "
                                 "batafsil ma'lumot replix.uz kabinetida doim mavjud.")
                return
            with db.scoped_as(company.id):
                _handle_company_free_text(chat_id, company, user_text)
        else:
            tg_send(chat_id, _REGISTER_HELP_TEXT)
        return

    history = get_history(chat_id)
    budget_tracker.set_notify_chat_id(chat_id)

    if monthly_report.is_monthly_report_request(user_text):
        try:
            since, until, period_label = monthly_report.resolve_monthly_period(user_text)
            data = monthly_report.gather_monthly_report_data(since, until, period_label)
            pdf_bytes = monthly_report.render_monthly_report_pdf(data)
            sent = tg_send_document(
                chat_id, f"oylik_hisobot_{since}_{until}.pdf", pdf_bytes,
                caption=f"\U0001F4CA Oylik target hisoboti: {period_label}",
            )
            if not sent:
                tg_send(chat_id, "⚠️ PDF yuborishda xatolik yuz berdi.")
        except Exception as e:
            logger.exception("Oylik hisobot xatosi")
            tg_send(chat_id, f"⚠️ Oylik hisobotni tayyorlashda xatolik: {e}")
        return

    try:
        verdict, history_text = orchestrator.classify_intent(user_text, history)
    except Exception as e:
        logger.exception("classify_intent xatosi")
        tg_send(chat_id, orchestrator.friendly_error_message(e))
        return

    history.append({"role": "user", "content": user_text})
    save_history(chat_id, history)

    if orchestrator.is_heavy_intent(verdict):
        tg_send(chat_id, "⏳ Qabul qildim, ishlab chiqyapman...")
        thread = threading.Thread(
            target=contextvars.copy_context().run,  # tenant kontekstini fon oqimiga ham o'tkazish
            args=(_run_heavy_in_background, chat_id, user_text, history_text, verdict),
            daemon=True,
        )
        thread.start()
        return

    try:
        result = orchestrator.execute_intent(verdict, user_text, history_text, chat_id)
    except Exception as e:
        logger.exception("execute_intent xatosi")
        tg_send(chat_id, orchestrator.friendly_error_message(e))
        return

    if result is not None:
        kv_store.set_json(f"last_report:{chat_id}", result)
        history.append({"role": "assistant", "content": result})
        save_history(chat_id, history)
        tg_send(chat_id, result)
        return

    try:
        answer = orchestrator.call_light_chat(KNOWLEDGE_BASE, history, max_tokens=1000)
    except Exception as e:
        logger.exception("Yengil chat xatosi")
        answer = orchestrator.friendly_error_message(e)
    history.append({"role": "assistant", "content": answer})
    save_history(chat_id, history)
    tg_send(chat_id, answer)


def _consume_telegram_link_token(token: str, chat_id: int, chat_type: str) -> "str | None":
    """2026-09, foydalanuvchi so'rovi ("telegram ulashni bosgandan keyin,
    avtomaticheskiy telegramga kirib, botga kirib startni bossa..."):
    `/connect-accounts/telegram/personal-link` yoki `.../group-link`
    tugmasi orqali yaratilgan bir martalik token'ni ishlatadi --
    shaxsiy (`Manager.telegram_user_id`) yoki guruh (`Company.
    telegram_group_id`) ulanishini AVTOMATIK bog'laydi, foydalanuvchi
    hech qanday ID'ni qo'lda ko'chirib-joylashtirmaydi.

    Token `kv_store`da ("tg_link_token:<token>" kaliti bilan) saqlanadi;
    `kv_store.py`da o'chirish metodi YO'Q, shuning uchun "iste'mol qilish"
    qiymatni `None` bilan ustidan yozish orqali amalga oshiriladi (keyingi
    urinishda `get_json` xuddi umuman topilmagandek `None` qaytaradi).
    Token 24 soatdan keyin ham amal qilmay qoladi. Muvaffaqiyatli bo'lsa
    foydalanuvchiga yuboriladigan tasdiqlash matnini, aks holda `None`ni
    (chaqiruvchi tomon oddiy /start oqimiga tushib ketadi) qaytaradi."""
    key = f"tg_link_token:{token}"
    data = kv_store.get_json(key, default=None)
    if not data or not isinstance(data, dict):
        return None
    kind = data.get("kind")
    company_id = data.get("company_id")
    created_at = data.get("created_at")
    # Sanasi yo'q yoki buzilgan token -- muddati o'tgan deb hisoblanadi.
    try:
        expired = (not created_at) or (
            (dt.datetime.utcnow() - dt.datetime.fromisoformat(created_at)).total_seconds() > 86400
        )
    except Exception:
        expired = True
    if expired:
        kv_store.set_json(key, None)
        return None
    # Noto'g'ri chat turida bosilsa -- token YONIB KETMASIN (foydalanuvchi
    # to'g'ri joyda qayta bosa olsin).
    if kind == "personal" and chat_type != "private":
        return "⚠️ Bu shaxsiy ulash havolasi -- botga guruhda emas, shaxsiy xabarda /start bosing."
    if kind in ("group", "tasks_group") and chat_type not in ("group", "supergroup"):
        return "⚠️ Bu guruhga qo'shish havolasi -- botni guruhga qo'shib, o'sha yerda /start bosing."
    if kind not in ("personal", "group", "tasks_group"):
        kv_store.set_json(key, None)
        return None
    kv_store.set_json(key, None)  # bir martalik -- darhol "iste'mol qilinadi" (muvaffaqiyatsiz bo'lsa ham qayta ishlatilmaydi)

    session = get_session()
    try:
        with db.unscoped():
            company = session.get(Company, company_id) if company_id else None
            if company is None:
                return None
            if kind == "personal":
                manager_id = data.get("manager_id")
                manager = session.get(Manager, manager_id) if manager_id else None
                if manager is None or manager.company_id != company_id or not manager.is_active:
                    return None
                # Shu Telegram hisobi ilgari BOSHQA xodimga (boshqa kompaniyada
                # ham bo'lishi mumkin) bog'langan bo'lsa -- o'sha bog'lanish
                # uziladi: bitta chat faqat BITTA hisobga tegishli.
                session.query(Manager).filter(
                    Manager.telegram_user_id == str(chat_id), Manager.id != manager.id,
                ).update({Manager.telegram_user_id: None}, synchronize_session=False)
                manager.telegram_user_id = str(chat_id)
                session.commit()
                save_history(chat_id, [])  # oldingi (boshqa hisob) suhbat konteksti AI'ga o'tmasin
                # 2026-09, foydalanuvchi so'rovi ("menejer topilganda siz
                # mana bu akkauntga ulandingiz, muvaffaqiyatli ulandingiz
                # degan xabar kelsin"): qaysi menejer sifatida (ism/rol)
                # ulanganini ANIQ ko'rsatamiz -- shunda noto'g'ri hisobga
                # (masalan boshqa menejerning havolasi orqali) ulanib
                # qolinmaganini o'zi tekshira oladi.
                role_label = "administrator" if manager.role == "admin" else "menejer"
                display_name = manager.full_name or manager.username
                return (
                    f"✅ Muvaffaqiyatli ulandingiz!\n\n"
                    f"Hisob: {display_name} ({role_label}, \"{company.name}\")\n\n"
                    "Bu shaxsiy chatga sizga tegishli narsalar keladi: qayta aloqa "
                    "eslatmalari va lidlar bo'yicha savollar. Umumiy xarajat/byudjet "
                    "hisobotlari bu yerga kelmaydi -- ular admin/guruh uchun."
                )
            if kind == "group":
                if _identifier_conflict(company_id, telegram_group_id=chat_id):
                    return "⚠️ Bu guruh boshqa kompaniyaga ulangan. Har bir kompaniya uchun alohida guruh oching."
                c = session.get(Company, company_id)
                c.telegram_group_id = str(chat_id)
                session.commit()
                save_history(chat_id, [])
                return (
                    f"✅ Ushbu guruh \"{company.name}\" kompaniyasiga ulandi. Targeting/xarajat va CPL "
                    "avtomatik pauza ogohlantirishlari, shuningdek lidlar haqidagi xabarlar endi shu guruhga keladi."
                )
            if kind == "tasks_group":
                # 2026-09, foydalanuvchi so'rovi ("vazifalar guruhi bo'ladi"):
                # `telegram_group_id`dan ALOHIDA -- faqat menejerlarning
                # kunlik lead-vazifalari (qayta aloqa eslatmalari) uchun.
                # HAR QANDAY menejer (nafaqat admin) ulay oladi -- pastdagi
                # `/sozlamalar/umumiy` sahifasidagi tugma orqali.
                if _identifier_conflict(company_id, telegram_group_id=chat_id):
                    return "⚠️ Bu guruh boshqa kompaniyaga ulangan. Har bir kompaniya uchun alohida guruh oching."
                c = session.get(Company, company_id)
                c.tasks_group_id = str(chat_id)
                session.commit()
                return (
                    f"✅ Ushbu guruh \"{company.name}\" kompaniyasining VAZIFALAR guruhi sifatida ulandi. "
                    "Qayta aloqa eslatmalari va menejerlarga oid lid-vazifalari endi shu guruhga keladi."
                )
            return None
    finally:
        session.close()


@_telegram_chat_scoped
def handle_command(chat_id: int, cmd: str, args: list[str], chat_type: str = "private") -> None:
    # 2026-09, XAVFSIZLIK TUZATISHI: /status, /analyze, /pause, /resume
    # to'g'ridan-to'g'ri platforma egasining GLOBAL Meta hisobiga ta'sir
    # qiladi (haqiqiy reklamani to'xtatish/ishga tushirish, uning hisobotini
    # ko'rsatish). Bular FAQAT platforma egasining o'z chatidan chaqirilishi
    # mumkin -- boshqача bo'lsa, istalgan kompaniya guruhidagi a'zo boshqa
    # birovning (Dunyabunya) haqiqiy reklamalarini boshqarib qo'yishi mumkin.
    if cmd in _OWNER_ONLY_COMMANDS and not _is_owner_telegram_chat(chat_id):
        tg_send(chat_id, _NOT_OWNER_TEXT)
        return
    if cmd == "/start":
        # 2026-09, foydalanuvchi so'rovi ("bitta tugma bilan telegram
        # ulash"): `?start=<token>` chuqur havola orqali kelgan bo'lsa
        # (`/connect-accounts` sahifasidagi "Ulash" tugmalari), token'ni
        # avtomatik iste'mol qilib, shaxsiy/guruh ulanishini o'zi bog'laydi
        # -- foydalanuvchi hech qanday ID ko'chirib-joylashtirmaydi. Token
        # noto'g'ri/eskirgan/yo'q bo'lsa pastdagi ODDIY /start oqimiga
        # o'tiladi (xatti-harakat o'zgarmaydi).
        if args:
            link_reply = _consume_telegram_link_token(args[0].strip(), chat_id, chat_type)
            if link_reply is not None:
                tg_send(chat_id, link_reply)
                return
        kv_store.set_json(_conv_key(chat_id), [])
        # 2026-09, foydalanuvchi so'rovi: "bot boshqala yozsa registratsiya
        # qiling va ozingizni qoshing dib qadamma qadam harbir bosqichni
        # chuntirsin webga link bersin" -- ILGARI /start HAR DOIM to'liq
        # "Men Targetolog, target buyurtma bering" (WELCOME_TEXT) xabarini
        # yuborardi, hatto hali HECH QANDAY kompaniyaga ulanmagan begona
        # odamga ham -- bu chalkashtirar edi (keyin erkin yozganda
        # bloklanib, "bu funksiya faqat egaga" degan tushunarsiz xabar
        # olardi). Endi uchta holat ANIQ ajratiladi.
        if _is_owner_telegram_chat(chat_id):
            # Byudjet/depozit ogohlantirishlari FAQAT platforma egasining
            # o'z chatiga yuborilishi kerak -- aks holda boshqa kompaniya
            # /start bosса, egasining byudjet xabarlari o'sha chatga
            # "o'g'irlanib" ketishi mumkin edi.
            budget_tracker.set_notify_chat_id(chat_id)
            tg_send(chat_id, WELCOME_TEXT)
        elif _is_registered_chat(chat_id):
            tg_send(chat_id, _REGISTERED_MEMBER_WELCOME_TEXT)
        else:
            tg_send(chat_id, _REGISTER_HELP_TEXT)
        return
    if cmd == "/status":
        tg_send(chat_id, kv_store.get_json(f"last_report:{chat_id}", default="Hali tahlil ishga tushirilmagan."))
        return
    if cmd == "/analyze":
        tg_send(chat_id, "⏳ Hisobni tahlil qilyapman...")
        ctx = contextvars.copy_context()  # tenant kontekstini fon oqimiga ham o'tkazish

        def _run_analyze():
            # Fon oqimidagi xato ilgari JIM yo'qolardi -- foydalanuvchi
            # "⏳"dan keyin hech narsa olmasdi.
            try:
                tg_send(chat_id, orchestrator.run_analysis_cycle(dry_run=False) or "Diqqatga loyiq narsa topilmadi.")
            except Exception as e:
                logger.exception("/analyze xatosi (chat_id=%s)", chat_id)
                tg_send(chat_id, f"⚠️ Tahlil bajarilmadi: {meta_api.safe_error_message(e)}")

        thread = threading.Thread(target=lambda: ctx.run(_run_analyze), daemon=True)
        thread.start()
        return
    if cmd == "/pause":
        if not args:
            tg_send(chat_id, "Foydalanish: /pause <reklama/adset/kampaniya ID>")
            return
        try:
            meta_api.pause_object(args[0])
            tg_send(chat_id, f"⏸ {args[0]} to'xtatildi.")
        except meta_api.MetaAPIError as e:
            tg_send(chat_id, f"⚠️ Xatolik: {meta_api.safe_error_message(e)}")
        return
    if cmd == "/resume":
        if not args:
            tg_send(chat_id, "Foydalanish: /resume <reklama/adset/kampaniya ID>")
            return
        try:
            meta_api.activate_object(args[0])
            tg_send(chat_id, f"▶️ {args[0]} ishga tushirildi.")
        except meta_api.MetaAPIError as e:
            tg_send(chat_id, f"⚠️ Xatolik: {meta_api.safe_error_message(e)}")
        return
    if cmd == "/vazifalar":
        # 2026-09, JONLI BUG TUZATISHI (foydalanuvchi so'rovi bilan
        # topilgan): `_format_standing_tasks_text()` ichidagi
        # `orchestrator._company_id_for_chat()` HALI hech qaysi
        # kompaniyaga ulanmagan ("yot") chat uchun ham STANDART (platforma
        # egasining haqiqiy) kompaniyaga tushib qolardi -- ya'ni begona
        # odam /vazifalar yozsa, platforma egasining haqiqiy target
        # vazifalari/hisobot vaqtlari (kampaniya nomlari bilan!) unga
        # ko'rsatilardi. Endi bunday chat uchun buning o'rniga ro'yxatdan
        # o'tish yo'riqnomasi yuboriladi.
        if not _is_registered_chat(chat_id):
            tg_send(chat_id, _REGISTER_HELP_TEXT)
            return
        tg_send(chat_id, _format_standing_tasks_text(chat_id))
        return
    if cmd == "/vazifa_off" and args:
        # 2026-09, JONLI BUG TUZATISHI: xuddi /vazifalar'dagi bilan bir
        # xil sabab -- hali ro'yxatdan o'tmagan chat uchun ham
        # `_company_id_for_chat()` STANDART kompaniyaga tushib qolardi,
        # ya'ni begona odam, agar platforma egasining haqiqiy T<id>/R<id>
        # raqamini bilsa/tахmin qilsa, uning HAQIQIY avtomatik yoqish/
        # o'chirish vazifasini BEKOR QILA OLARDI.
        if not _is_registered_chat(chat_id):
            tg_send(chat_id, _REGISTER_HELP_TEXT)
            return
        _deactivate_standing_task(chat_id, args[0])
        return
    if cmd == "/id":
        tg_send(
            chat_id,
            f"Sizning Telegram ID'ingiz: {chat_id}\n\n"
            "Buni CRM'dagi \"Menejerlar\" bo'limida shu hisobingizning "
            "\"Telegram ID\" maydoniga kiritib qo'ying (admin ham kiritib "
            "berishi mumkin) -- shundan keyin \"Qayta aloqa\" eslatmalari "
            "har kuni shaxsan shu yerga yuboriladi.",
        )
        return
    if cmd == "/groupid":
        # 2026-09 multi-tenant (foydalanuvchi so'rovi: "har bir kompaniya o'z
        # guruhiga targeting/lead ma'lumotini olsin"): `/id`ning guruh
        # versiyasi -- shu GURUHNING o'z (manfiy) chat_id'sini qaytaradi,
        # kompaniya admin buni "Akkauntlarni ulash" sahifasidagi "Telegram
        # guruh ID" maydoniga joylashtiradi. `webhook()` chat turidan qat'iy
        # nazar `chat_id`ni bir xil aniqlaydi, shuning uchun bu yerda
        # qo'shimcha guruh/shaxsiy chat farqlash shart emas.
        tg_send(
            chat_id,
            f"Ushbu guruhning Telegram ID'si: {chat_id}\n\n"
            "Buni CRM'dagi \"Akkauntlarni ulash\" sahifasidagi \"Telegram guruh "
            "ID\" maydoniga kiritib saqlang -- shundan keyin targeting/xarajat "
            "va CPL avtomatik pauza ogohlantirishlari shu guruhga yuboriladi.",
        )
        return
    if not _is_registered_chat(chat_id):
        tg_send(chat_id, _REGISTER_HELP_TEXT)
        return
    tg_send(chat_id, "Noma'lum buyruq. /start yozing.\n\nQo'shimcha buyruqlar: /vazifalar (doimiy vazifalar ro'yxati), /vazifa_off <ID> (birini bekor qilish), /id (Telegram ID'ingizni ko'rsatish), /groupid (shu guruhning ID'sini ko'rsatish).")


@_telegram_chat_scoped
def _format_standing_tasks_text(chat_id: int) -> str:
    """`/vazifalar` buyrug'iga javob -- shu CHATNING kompaniyasiga tegishli
    FAOL doimiy (schedule_on_off/schedule_report) vazifalarni ro'yxat
    qiladi. MUHIM: ID'lar oldiga `T` (task) yoki `R` (report) prefiksi
    qo'yiladi -- ikkala jadval alohida o'zining ID ketma-ketligidan
    boshlangani uchun (masalan T1 va R1 ikki XIL yozuv bo'lishi mumkin),
    prefikssiz bare-ID bilan `/vazifa_off` qaysi jadvalga tegishli ekanini
    bilolmay, XATO yozuvni bekor qilib qo'yishi mumkin edi -- shu bug
    oldini olish uchun ID'lar ENDI hech qachon bare raqam sifatida
    ko'rsatilmaydi/qabul qilinmaydi.

    2026-09, MUHIM ko'p-kompaniyalilik tuzatishi (foydalanuvchi so'rovi:
    "kompaniyalar orasida ma'lumotlar aralashib ketvoti, tg hisobot
    aralash"): ILGARI bu funksiya BARCHA kompaniyalarning faol vazifalarini
    (kampaniya nomlari bilan!) HAR QANDAY kompaniyaning Telegram
    guruhiga/chatiga ko'rsatardi -- `/vazifalar` yozgan har qanday
    menejer boshqa kompaniyalarning targeting jadvalini ko'rar edi. Endi
    FAQAT so'ragan chatning O'Z kompaniyasiga tegishli vazifalar
    ko'rsatiladi."""
    from db import StandingTask, StandingReport
    company_id = _telegram_chat_company_id(chat_id)  # shaxsiy chat ham (menejer orqali)
    session = get_session()
    try:
        tasks = (
            session.query(StandingTask)
            .filter_by(is_active=True, company_id=company_id)
            .order_by(StandingTask.id).all()
        )
        reports = (
            session.query(StandingReport)
            .filter_by(is_active=True, company_id=company_id)
            .order_by(StandingReport.id).all()
        )
        lines = ["\U0001F4CB Faol doimiy vazifalar:\n"]
        if not tasks and not reports:
            lines.append("Hozircha yo'q.")
        if tasks:
            lines.append("⏰ Avtomatik yoqish/o'chirish:")
            for t in tasks:
                lines.append(f"  T{t.id} — {t.object_name or t.object_id}: {t.on_time} da yoqiladi, {t.off_time} da o'chadi")
        if reports:
            lines.append("\n\U0001F4CA Qo'shimcha hisobot vaqtlari:")
            for r in reports:
                lines.append(f"  R{r.id} — har kuni soat {r.time_hhmm}" + (f" ({r.label})" if r.label else ""))
        lines.append("\nBekor qilish uchun: /vazifa_off T1 (yoki R1) -- yuqoridagi ID bilan.")
        return "\n".join(lines)
    finally:
        session.close()


def _deactivate_standing_task(chat_id: int, raw_id: str) -> None:
    """`raw_id` — `T<id>` (StandingTask) yoki `R<id>` (StandingReport)
    prefiksli identifikator (`/vazifalar` chiqargani bilan bir xil). Prefikssiz
    bare raqam qabul qilinmaydi -- ikki jadval ID'lari mos kelib qolib,
    noto'g'ri yozuv bekor qilinishining oldini olish uchun ataylab shunday.

    2026-09, MUHIM ko'p-kompaniyalilik tuzatishi (`_format_standing_tasks_
    text()`dagi bilan bir xil sabab): ILGARI bu funksiya ID bo'yicha
    to'g'ridan-to'g'ri `session.get()` qilardi -- hech qanday egalik
    tekshiruvisiz, ya'ni ID'ni bilgan/taxmin qilgan har qanday kompaniya
    boshqa kompaniyaning vazifasini bekor qila olardi. Endi topilgan
    yozuvning `company_id`si so'ragan chatning O'Z kompaniyasiga mos
    kelishi SHART."""
    from db import StandingTask, StandingReport
    raw = (raw_id or "").strip().upper()
    if len(raw) < 2 or raw[0] not in ("T", "R") or not raw[1:].isdigit():
        tg_send(chat_id, "ID formati noto'g'ri. Masalan: /vazifa_off T3 yoki /vazifa_off R2 (aniq ID'ni /vazifalar orqali ko'ring).")
        return
    kind, item_id = raw[0], int(raw[1:])
    model = StandingTask if kind == "T" else StandingReport
    # Reklamani yoqish/o'chirish jadvalini (T) faqat egasi bekor qila oladi --
    # oddiy menejer yoki guruh a'zosi emas.
    if kind == "T" and not _is_owner_telegram_chat(chat_id):
        tg_send(chat_id, _NOT_OWNER_TEXT)
        return
    company_id = _telegram_chat_company_id(chat_id)
    if company_id is None:
        tg_send(chat_id, _REGISTER_HELP_TEXT)
        return
    session = get_session()
    try:
        obj = session.get(model, item_id)
        if not obj or not obj.is_active or obj.company_id != company_id:
            tg_send(chat_id, f"{raw} topilmadi yoki allaqachon bekor qilingan. /vazifalar bilan ro'yxatni tekshiring.")
            return
        obj.is_active = False
        session.commit()
        if kind == "T":
            tg_send(chat_id, f"✅ {raw} vazifasi ({obj.object_name or obj.object_id}) bekor qilindi.")
        else:
            tg_send(chat_id, f"✅ {raw} qo'shimcha hisobot vazifasi bekor qilindi.")
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Web AI yordamchi (o'ng pastdagi dumaloq tugma orqali ochiladigan chat)
#
# HAR BIR foydalanuvchi (menejer ham, admin ham) savol-javob qila oladi --
# bu qism DOIM arzon: METRIC (haqiqiy Meta/CRM ma'lumotidan, LLM'siz,
# `build_admin_report` orqali) yoki GENERAL (OpenAI, `call_light_chat`)
# yo'liga tushadi. FAQAT ADMIN uchun esa ACTION (target yoqish/o'chirish,
# doimiy vazifa qo'shish/bekor qilish) va ANALYSIS (to'liq audit, Claude
# Sonnet ishlatadi) ham ochiq -- xuddi Telegram botga yozgandagidek. Oddiy
# menejer bunday buyruq yozsa, xavfsizlik uchun bajarilmaydi -- shunday
# xabar bilan javob qaytariladi (haqiqiy Meta hisobini menejer bevosita
# o'zgartira olmasligi kerak).
# ---------------------------------------------------------------------------

def _web_chat_history_key() -> str:
    return f"web_chat_history:{current_user.id}"


@app.route("/api/assistant", methods=["POST"])
@login_required
def api_assistant():
    # 2026-09, tariflar tizimi ("без искусственного интеллекта и без
    # каких-то трат" -- foydalanuvchining aniq so'rovi): bu vidjet HAR BIR
    # so'rovda OpenAI xarajatini keltirib chiqaradi -- shuning uchun
    # "sinov"/"boshlang'ich" tarifidagi kompaniyalar uchun server tomonda
    # ham yopiladi (vidjetning o'zi ham shu tarifdagilarga `base.html`da
    # ko'rsatilmaydi, lekin to'g'ridan-to'g'ri API chaqirilishining oldini
    # olish uchun bu tekshiruv MUHIM).
    company = _current_company()
    if company is not None and not plans.ai_enabled_for_plan(company.plan):
        return jsonify({
            "reply": "AI-yordamchi sizning tarifingizda mavjud emas. "
                     "\"Biznes\" yoki \"Ekspert\" tarifiga o'ting -- tafsilotlar /tariflar sahifasida.",
        }), 403
    data = request.get_json(silent=True) or {}
    user_text = (data.get("message") or "").strip()
    if not user_text:
        return jsonify({"error": "Xabar bo'sh."}), 400
    user_text = user_text[:2000]

    history_key = _web_chat_history_key()
    history = kv_store.get_json(history_key, default=[])
    is_admin = current_user.role == "admin"

    # 2026-10-01 XAVFSIZLIK TUZATISHI (audit): `orchestrator.execute_intent`
    # (target pauza/resume, byudjet, to'liq tahlil, metrika) kompaniya
    # tokenisiz ishlaydi -- ya'ni PLATFORMA EGASINING global Meta hisobiga
    # tegadi. ILGARI istalgan kompaniya admini shu yerdan egasining
    # reklamasini to'xtatishi, menejer esa egasining xarajat/CPL'ini ko'rishi
    # mumkin edi. Endi boshqa kompaniyalar Telegram'dagi kabi FAQAT o'z
    # ma'lumotlari asosidagi savol-javob oladi (reklama boshqaruvi yo'q).
    if company is not None and company.id != db.get_default_company_id():
        history.append({"role": "user", "content": user_text})
        try:
            snapshot = _company_ai_snapshot(company.id)
            prompt = (
                f"{_web_assistant_system_prompt(company)}\n\n---\n\n"
                f"# \"{company.name}\" kompaniyasining bugungi qisqacha holati\n\n{snapshot}\n"
                "Faqat shu kompaniyaga oid savollarga javob ber. Reklama hisobini "
                "boshqarish (target yoqish/o'chirish/pauza, byudjet) bu chatdan mumkin "
                "emas -- bunday so'rov kelsa, buni \"Target\" yoki \"Avtopilot\" "
                "bo'limidan qilish kerakligini ayt."
            )
            result = orchestrator.call_light_chat(prompt, history, max_tokens=800)
        except Exception as e:
            logger.exception("Web yordamchi (kompaniya) xatosi (company_id=%s)", company.id)
            result = orchestrator.friendly_error_message(e)
        unanswered = bool(result and "[[UNANSWERED]]" in result)
        if unanswered:
            result = result.replace("[[UNANSWERED]]", "").strip()
        history.append({"role": "assistant", "content": result})
        kv_store.set_json(history_key, history[-12:])
        if unanswered:
            session = get_session()
            try:
                _log_unanswered_question(session, current_user.full_name or current_user.username, user_text)
            finally:
                session.close()
        return jsonify({"reply": result, "is_admin": is_admin})

    try:
        verdict, history_text = orchestrator.classify_intent(user_text, history)
    except Exception as e:
        logger.exception("Web yordamchi: classify_intent xatosi")
        return jsonify({"reply": orchestrator.friendly_error_message(e)})

    history.append({"role": "user", "content": user_text})

    if not is_admin and any(k in verdict for k in ("ACTION", "ANALYSIS", "BUDGET")):
        reply = (
            "Bu turdagi amal (target yoqish/o'chirish, byudjet qayd etish yoki "
            "to'liq tahlil) faqat ADMIN akkaunt uchun ochiq. Menejer sifatida "
            "faqat ma'lumot/statistika so'rashingiz mumkin -- masalan \"bugun "
            "necha lead keldi\" yoki \"CPL qancha\"."
        )
        history.append({"role": "assistant", "content": reply})
        kv_store.set_json(history_key, history[-12:])
        return jsonify({"reply": reply, "is_admin": is_admin})

    # ADMIN uchun doimiy vazifalar (schedule_on_off/schedule_report)
    # to'g'ri "chat"ga bog'lanishi uchun sun'iy, lekin barqaror chat_id --
    # Telegram'ning haqiqiy ID maydoni bilan HECH QACHON to'qnashmasligi
    # uchun ataylab juda katta MANFIY son qilib tuzilgan (Telegram foydalanuvchi
    # ID'lari doim musbat). Web'dan yaratilgan vazifalar /settings/tasks
    # sahifasida ko'rinadi; Telegram'ga bildirishnoma yuborilmaydi (haqiqiy
    # Telegram chat yo'q) -- bu kutilgan holat, xato emas.
    web_chat_id = -(9_000_000_000_000 + int(current_user.id)) if is_admin else None

    try:
        result = orchestrator.execute_intent(verdict, user_text, history_text, web_chat_id)
    except Exception as e:
        logger.exception("Web yordamchi: execute_intent xatosi")
        result = orchestrator.friendly_error_message(e)

    unanswered = False
    if result is None:
        try:
            result = orchestrator.call_light_chat(_web_assistant_system_prompt(company), history, max_tokens=800)
        except Exception as e:
            logger.exception("Web yordamchi: call_light_chat xatosi")
            result = orchestrator.friendly_error_message(e)
        if result and "[[UNANSWERED]]" in result:
            unanswered = True
            result = result.replace("[[UNANSWERED]]", "").strip()

    history.append({"role": "assistant", "content": result})
    kv_store.set_json(history_key, history[-12:])

    if unanswered:
        session = get_session()
        try:
            _log_unanswered_question(session, current_user.full_name or current_user.username, user_text)
        finally:
            session.close()

    return jsonify({"reply": result, "is_admin": is_admin})


# ---------------------------------------------------------------------------
# 2026-09, "AI-yordamchi javob-relesi" so'rovi: AI javob topolmagan savol
# haqida platforma egasiga Telegram orqali ogohlantirish ketadi
# (`_log_unanswered_question()`/`_handle_company_free_text()`, yuqorida --
# `tg_send_tracked()` orqali, `notify_chat_id`/`notify_message_id` bilan
# `AssistantUnanswered`ga saqlanadi). Platforma egasi SHU xabarga Telegram
# ichida oddiygina REPLY qilib javob yozsa, javob ASL so'ragan suhbatga
# (web-vidjet tarixi yoki tegishli Telegram chat) avtomatik qaytariladi --
# bu funksiya SHU relesning o'zi.
# ---------------------------------------------------------------------------

def _try_handle_assistant_reply(chat_id: int, message: dict) -> bool:
    """`webhook()`dan, ODATDAGI buyruq/erkin-matn dispetcheridan OLDIN
    chaqiriladi. `True` qaytarsa -- bu xabar "javob-rele"si sifatida
    to'liq ishlov berilgan, webhook shu yerda to'xtashi kerak. `False` --
    hech narsa mos kelmadi (yoki reply umuman yo'q), chaqiruvchi ODATDAGI
    yo'lga (buyruq/mention/erkin-matn) o'tishi kerak -- bu funksiya HECH
    QACHON haqiqiy foydalanuvchi xabarini "yutib" yubormasligi kerak.

    XAVFSIZLIK + TO'G'RILIK (MUHIM): Telegram'ning `message_id`si HAR BIR
    CHAT ICHIDA mustaqil hisoblanadi (global emas) -- shuning uchun
    moslashtirish FAQAT `notify_message_id` bo'yicha emas, ANIQ o'sha
    xabar yuborilgan `notify_chat_id` bilan BIRGA (ikkalasi ham) bo'lishi
    SHART, aks holda boshqa chatdagi tasodifan bir xil raqamli xabarga
    REPLY qilingan xabar noto'g'ri savolga "javob" sifatida bog'lanib
    qolishi mumkin edi. Ustiga, `_is_owner_telegram_chat()` bilan
    qo'shimcha mustaqil tasdiq ham talab qilinadi -- bitta tekshiruv
    yetarli bo'lmasin."""
    reply_to = message.get("reply_to_message")
    if not reply_to or not reply_to.get("message_id"):
        return False
    if not _is_owner_telegram_chat(chat_id):
        # Faqat platforma egasining O'Z chatidan kelgan REPLY'lar
        # ko'rib chiqiladi -- boshqa har qanday chat oddiy xabar sifatida
        # (odatdagi dispetcherga) davom etadi.
        return False

    session = get_session()
    try:
        with db.unscoped():
            row = (
                session.query(AssistantUnanswered)
                .filter_by(
                    notify_message_id=reply_to["message_id"],
                    notify_chat_id=str(chat_id),
                    answered_at=None,
                )
                .first()
            )
            if row is None:
                return False

            answer_text = (message.get("text") or "").strip()
            if not answer_text:
                return False

            # Javob bergan kishining ismi: avval shu chatga bog'langan
            # Manager (`telegram_user_id`) bo'lsa uning to'liq ismi,
            # aks holda Telegram'ning o'z `from.first_name`/`username`i.
            manager = session.query(Manager).filter_by(telegram_user_id=str(chat_id)).first()
            from_info = message.get("from") or {}
            answered_by = (
                (manager.full_name if manager and manager.full_name else None)
                or from_info.get("first_name")
                or from_info.get("username")
                or "Admin"
            )

            row.answered_at = dt.datetime.utcnow()
            row.answered_by = answered_by
            row.answer_text = answer_text[:2000]
            session.commit()

            # `with db.unscoped()`dan chiqishdan OLDIN (va `session.close()`
            # dan OLDIN) kerakli maydonlarni oddiy Python o'zgaruvchilariga
            # ko'chirib olamiz -- `expire_on_commit` sababli obyektning o'zi
            # keyinroq (sessiya yopilgandan keyin) ishlatilsa DetachedInstance
            # xatosiga olib kelishi mumkin edi.
            origin = row.origin
            origin_manager_id = row.manager_id
            origin_chat_id = row.chat_id

        # 2026-09, foydalanuvchi so'rovi ("Replix admin bo'lib javob
        # berilsin, shaxsiy ism emas -- webda ham, Telegramda ham"):
        # asl javob beruvchining ismi ichki audit uchun (`row.answered_by`,
        # superadmin panelida ko'rinadi) saqlanadi, lekin ASL SO'RAGAN
        # KISHIGA yetkaziladigan matnda DOIM umumiy "Replix admin"
        # brendi ko'rsatiladi (shaxsiy ism/username sizib chiqmasin).
        relay_text = f"\U0001F464 Replix admin javob berdi:\n{answer_text}"
        if origin == "web":
            if origin_manager_id:
                key = f"web_chat_history:{origin_manager_id}"
                history = kv_store.get_json(key, default=[])
                history.append({"role": "assistant", "content": relay_text})
                kv_store.set_json(key, history[-12:])  # web-vidjet tarixi bilan bir xil chegara (12)
            # `manager_id is None` -- kutilmagan holat (web-yo'l doim
            # manager_id'ni to'ldiradi), lekin xato bermasdan jim
            # o'tkaziladi -- javob-relesi ishlamasa ham platforma egasi
            # "✅ yuborildi" ko'rmaydi (pastga qarang), shu bilan sezadi.
        elif origin == "telegram" and origin_chat_id:
            try:
                target_chat_id = int(origin_chat_id)
            except (TypeError, ValueError):
                target_chat_id = None
            if target_chat_id is not None:
                tg_send(target_chat_id, relay_text)

        tg_send(chat_id, "✅ Javobingiz yuborildi.")
        return True
    except Exception:
        logger.exception("AI-yordamchi javob-relesi xatosi (chat_id=%s)", chat_id)
        return False
    finally:
        session.close()


_TG_SEEN_UPDATES: "collections.OrderedDict[int, bool]" = collections.OrderedDict()
_TG_SEEN_LOCK = threading.Lock()


def _telegram_update_seen(update_id) -> bool:
    """`update_id` avval ko'rilgan bo'lsa True; aks holda belgilab False.
    Jarayon xotirasida oxirgi 5000 ta saqlanadi."""
    if update_id is None:
        return False
    with _TG_SEEN_LOCK:
        if update_id in _TG_SEEN_UPDATES:
            return True
        _TG_SEEN_UPDATES[update_id] = True
        while len(_TG_SEEN_UPDATES) > 5000:
            _TG_SEEN_UPDATES.popitem(last=False)
    return False


@app.route("/api/webhook", methods=["POST"])
@csrf.exempt  # Telegram server-serverga chaqiradi -- brauzer sessiyasi/CSRF tokeni yo'q
def webhook():
    # 2026-09 xavfsizlik auditi: `TELEGRAM_WEBHOOK_SECRET` sozlangan bo'lsa,
    # Telegram'ning `X-Telegram-Bot-Api-Secret-Token` sarlavhasi SHART
    # (`_telegram_webhook_authorized()` izohiga qarang).
    if not _telegram_webhook_authorized():
        return jsonify({"ok": False, "error": "unauthorized"}), 403
    update = request.get_json(silent=True) or {}
    # Tahrirlangan xabar (`edited_message`) QAYTA ishlanmaydi -- aks holda
    # "/pause" yoki AI so'rovi tahrirdan keyin ikkinchi marta bajarilardi.
    message = update.get("message")
    if not message or "text" not in message:
        return jsonify({"ok": True})
    # Telegram javobni kutmay qolsa bir xil update'ni QAYTA yuboradi --
    # bir update faqat bir marta ishlanadi.
    if _telegram_update_seen(update.get("update_id")):
        return jsonify({"ok": True})

    chat_id = message["chat"]["id"]
    chat_type = message.get("chat", {}).get("type", "private")
    text = message["text"].strip()

    # Fail-closed tenant rejimi: chat qaysi kompaniyaga tegishli bo'lsa,
    # butun ishlov berish FAQAT o'sha kompaniya doirasida bajariladi.
    # Ro'yxatdan o'tmagan chat uchun kontekst bo'sh qoladi -- u hech bir
    # kompaniyaning ma'lumotini o'qiy olmaydi.
    with db.scoped_as(_telegram_chat_company_id(chat_id)):
        return _handle_telegram_message(chat_id, chat_type, text, message)


def _telegram_chat_company_id(chat_id: int) -> "int | None":
    """Telegram chat -> kompaniya id: platforma egasining chati -> standart
    kompaniya, aks holda `_resolve_telegram_company()`. Topilmasa `None`
    (yot chat -- hech bir kompaniyaning ma'lumotiga kira olmaydi)."""
    try:
        if _is_owner_telegram_chat(chat_id):
            return db.get_default_company_id()
        company, _manager = _resolve_telegram_company(chat_id)
        return company.id if company is not None else None
    except Exception:
        logger.exception("Telegram chat -> kompaniya aniqlashda xato (chat_id=%s)", chat_id)
        return None


def _handle_telegram_message(chat_id: int, chat_type: str, text: str, message: dict):

    try:
        if _try_handle_assistant_reply(chat_id, message):
            return jsonify({"ok": True})
    except Exception:
        # `_try_handle_assistant_reply()`ning o'zi ICHKARIDA try/except
        # bilan o'ralgan (hech qachon bu yergacha xato tashlab yetib
        # kelmasligi kerak) -- bu tashqi qatlam FAQAT qo'shimcha
        # kafolat: ISTALGAN kutilmagan xato ham botning ODATDAGI
        # ishlashini (pastdagi dispetcher) hech qachon to'xtatmasligi
        # kerak.
        logger.exception("Webhook: javob-rele tekshiruvida kutilmagan xatolik")

    try:
        if text.startswith("/"):
            parts = text.split()
            cmd, _, target_bot = parts[0].partition("@")
            # "/pause@BoshqaBot" -- boshqa botga yozilgan buyruq, bizniki emas.
            our_bot = (_get_bot_identity().get("username") or "").lower()
            if target_bot and our_bot and target_bot.lower() != our_bot:
                return jsonify({"ok": True})
            handle_command(chat_id, cmd, parts[1:], chat_type)
        elif chat_type in ("group", "supergroup") and not _is_bot_addressed(message):
            # 2026-09, XAVFSIZLIK/XARAJAT TUZATISHI: guruh chatida odamlar
            # o'zaro oddiy gaplashganda bot javob QAYTARMASLIGI kerak --
            # aks holda har bir xabar uchun (LLM) chaqiruv ketadi va token
            # tugab qoladi. Bot faqat unga to'g'ridan-to'g'ri murojaat
            # qilinganda (@username mention yoki uning javobiga reply)
            # ishlaydi -- shaxsiy (private) chatlarda bu cheklov qo'llanmaydi.
            pass
        else:
            handle_free_text(chat_id, text)
    except Exception:
        logger.exception("Webhook xatosi")
        tg_send(chat_id, "⚠️ Kutilmagan ichki xatolik yuz berdi.")
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Instagram Direct + Facebook Messenger webhook (real-time) -- 2026-09,
# foydalanuvchi so'rovi (item 9): "yangi Instagram DM kelganda Meta
# webhook orqali DBga yozilsin. Polling/Yangilash faqat fallback va
# initial sync bo'lsin." QO'LDA QADAM (BU KOD AVTOMATLASHTIRA OLMAYDI):
# Meta App Dashboard -> Webhooks bo'limida IKKALA ob'ekt tab'i UCHUN HAM
# (Instagram VA Page -- MUSTAQIL ravishda ikkalasi) bir xil Callback URL
# (`https://<domen>/webhooks/instagram`) va Verify Token
# (`META_WEBHOOK_VERIFY_TOKEN` ENV bilan BIR XIL qiymat) kiritilib,
# "messages" maydoniga obuna bo'lish kerak -- Facebook xabarlari faqat
# Instagram tab'i ulangan bo'lsa YETIB KELMAYDI, "Page" tab'i ALOHIDA
# ulanishi shart. Boshqa webhook route'lar (`/api/webhook`,
# `/api/webhook/leads/<token>`) bilan bir xil konvensiya: login/CSRF
# SHART EMAS, har doim tezkor 200 qaytariladi.
# ---------------------------------------------------------------------------

def _ingest_leadgen_events(events) -> None:
    """Fon oqimi: real-vaqt `leadgen` lidlarini CRM'ga yozadi. Xato bo'lsa
    lid yo'qolmaydi -- polling (har 15 daqiqa) uni baribir topadi."""
    for page_id, leadgen_id, form_id in events:
        try:
            res = lead_sync.ingest_webhook_lead(page_id, leadgen_id, form_id)
            logger.info("Leadgen webhook: page=%s lead=%s -> %s", page_id, leadgen_id, res)
        except Exception as e:  # noqa: BLE001
            logger.warning("Leadgen webhook: lidni yozib bo'lmadi (page=%s, lead=%s): %s -- polling zaxirada",
                           page_id, leadgen_id, meta_api.safe_error_message(e))


@app.route("/webhooks/instagram", methods=["GET"])
def instagram_webhook_verify():
    """Meta'ning webhook VERIFIKATSIYA handshake'i -- Callback URL Meta App
    Dashboard'da saqlanganda Meta shu GET so'rovni yuboradi:
    `?hub.mode=subscribe&hub.verify_token=...&hub.challenge=...`.
    `hub.verify_token` bizning `META_WEBHOOK_VERIFY_TOKEN`imizga TENG
    bo'lsa -- `hub.challenge`ning O'ZINI (oddiy matn, JSON EMAS)
    qaytaramiz, Meta shu bilan Callback URL'ni tasdiqlaydi; aks holda 403."""
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge", "")
    if (
        mode == "subscribe" and token
        and meta_api.META_WEBHOOK_VERIFY_TOKEN
        and token == meta_api.META_WEBHOOK_VERIFY_TOKEN
    ):
        return Response(challenge, mimetype="text/plain")
    return Response("Verification token mismatch", status=403)


@app.route("/webhooks/instagram", methods=["POST"])
@csrf.exempt  # Meta server-serverga chaqiradi (imzo bilan tekshiriladi) -- CSRF tokeni yo'q
def instagram_webhook_receive():
    """Meta'dan REAL-TIME kelgan Instagram DM VA Facebook Messenger
    hodisalari. AVVAL `X-Hub-Signature-256` imzosini
    (`meta_api.verify_webhook_signature`) tekshiradi -- SOXTA so'rovlar
    (imzosiz/noto'g'ri imzo bilan) 401 bilan rad etiladi, aks holda
    ISTALGAN kishi bazaga yolg'on "yangi xabar" yozdira olardi. So'ng har
    bir `entry[].messaging[]` elementini `entry[].id` (=Page ID) bo'yicha
    topilgan kompaniyaga `ig_dm_sync.ingest_webhook_message()` orqali
    yozadi. BITTA elementdagi kutilmagan xato butun so'rovni to'xtatmaydi
    (logga yozilib, keyingi elementga o'tiladi) -- Meta HAR DOIM tezkor
    200 kutadi.

    2026-09 TUZATISH (foydalanuvchi so'rovi: "facebookdan keladigan,
    instagramdan keladigan sms xabarnomalarimiz bor... o'shalar
    kelmayapti, ulanmayapti"): Meta bitta xabar hodisasini payload'ining
    top-level `"object"` maydoni orqali ikki xil yuboradi -- Instagram
    Direct uchun `"instagram"`, Facebook Page/Messenger uchun `"page"`.
    Ikkalasining `entry[].messaging[]` tuzilishi BIR XIL, shuning uchun
    faqat qaysi "object" kelganini `channel`ga aylantirib, xuddi shu
    ishlov berish yo'lidan o'tkazish YETARLI.

    MUHIM -- BU FAQAT KOD TOMONIDAGI YARIM QISM: Facebook xabarlari shu
    yerga umuman YETIB KELISHI uchun Meta App Dashboard -> Webhooks
    bo'limida ALOHIDA "Page" ob'ekti tab'i (xuddi shu Callback URL va
    Verify Token bilan, "messages" maydoniga obuna) HAM qo'lda
    ulanishi/tasdiqlanishi kerak -- bu kod orqali avtomatlashtirib
    bo'lmaydigan tashqi qadam (Instagram tab'idan MUSTAQIL)."""
    raw_body = request.get_data()
    signature = request.headers.get("X-Hub-Signature-256")
    if not meta_api.verify_webhook_signature(raw_body, signature):
        return jsonify({"ok": False, "error": "invalid signature"}), 401

    payload = request.get_json(silent=True) or {}
    object_type = payload.get("object")
    if object_type == "instagram":
        channel = "instagram"
    elif object_type == "page":
        channel = "facebook"
    else:
        return jsonify({"ok": True})

    # 2026-10, foydalanuvchi so'rovi ("instant formadan lidlar srazu srazu
    # tushsin"): Page webhook'ining `leadgen` hodisasi -- forma to'ldirilgan
    # ZAHOTI keladi. Meta tez 200 kutadi, shuning uchun lidni o'qish/yozish
    # fon oqimida. 15 daqiqalik polling zaxira bo'lib qoladi.
    if object_type == "page":
        leadgen_events = [
            (str(entry.get("id") or (ch.get("value") or {}).get("page_id") or ""),
             str((ch.get("value") or {}).get("leadgen_id") or ""),
             (ch.get("value") or {}).get("form_id"))
            for entry in payload.get("entry", [])
            for ch in (entry.get("changes") or [])
            if ch.get("field") == "leadgen"
        ]
        leadgen_events = [e for e in leadgen_events if e[0] and e[1]]
        if leadgen_events:
            threading.Thread(target=_ingest_leadgen_events, args=(leadgen_events,), daemon=True).start()

    session = get_session()
    try:
        with db.unscoped():
            for entry in payload.get("entry", []):
                page_id = entry.get("id")
                if not page_id:
                    continue
                company = session.query(Company).filter_by(meta_page_id=page_id).first()
                if company is None or not company.is_active:
                    continue
                for m in entry.get("messaging", []):
                    try:
                        message = m.get("message") or {}
                        # 2026-09, foydalanuvchi so'rovi ("smsdan target
                        # yoqilinadi... o'shani aniqlash yo'lini
                        # topishimiz kerak"): agar suhbat "Xabar yuborish"
                        # tugmali (Click-to-Message) reklamadan
                        # boshlangan bo'lsa, Meta shu maydonni yuboradi --
                        # ba'zan `m`ning o'zida (m.me/ads referral),
                        # ba'zan `message.referral` ichida (ads that
                        # click to message) keladi, shuning uchun
                        # ikkalasi ham tekshiriladi.
                        referral = m.get("referral") or message.get("referral") or {}
                        source_ad_id = referral.get("ad_id")
                        with db.scoped_as(company.id):
                            ig_dm_sync.ingest_webhook_message(
                                company,
                                sender_id=(m.get("sender") or {}).get("id"),
                                recipient_id=(m.get("recipient") or {}).get("id"),
                                message_id=message.get("mid"),
                                text=message.get("text"),
                                timestamp_ms=m.get("timestamp"),
                                is_echo=bool(message.get("is_echo")),
                                channel=channel,
                                source_ad_id=source_ad_id,
                            )
                    except Exception:
                        logger.exception(
                            "Instagram/Facebook webhook: bitta xabarni yozishda xato (page_id=%s, channel=%s)",
                            page_id, channel,
                        )
    except Exception:
        logger.exception("Instagram/Facebook webhook: kutilmagan xato")
    finally:
        session.close()

    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

@app.route("/login", methods=["GET", "POST"])
def login():
    # Kirgan foydalanuvchi /login'ga qaytsa -- sidebar ichida login formasi
    # chiqib qolmasin (dizayn auditida topilgan), /signup kabi dashboard'ga.
    if request.method == "GET" and current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        session = get_session()
        try:
            # Login -- kompaniya hali noma'lum, username GLOBAL noyob.
            with db.unscoped():
                m = session.query(Manager).filter_by(username=username, is_active=True).first()
                if m and m.check_password(password):
                    login_user(ManagerUser(m))
                    return redirect(url_for("dashboard"))
        finally:
            session.close()
        flash(lang_module.translate("login.flash_bad_credentials", g.lang), "error")
    return render_template("login.html")


@app.route("/mening-profilim")
@login_required
def my_profile():
    """2026-09, foydalanuvchi so'rovi ("menejerlar akkauntini nastroyka
    degan joyi yo'q... minimalniy qilib qo'shish kerak, ya'ni menejerga
    kerak nastroykalarni qo'shib qo'yish kerak... telegram ulash, telegram
    guruhlarni ulash"): HAR QANDAY tizimga kirgan hisob (admin ham, oddiy
    menejer ham, module-ruxsatidan QAT'IY NAZAR) shu yerdan o'zining
    shaxsiy Telegramini va kompaniyaning "vazifalar guruhi"ni bitta tugma
    bilan ulay oladi -- `/sozlamalar/...` bo'limlaridan FARQLI, bu sahifa
    hech qanday modulga bog'liq emas (chunki oddiy menejerda standart
    bo'yicha "settings" moduli yo'q -- `permissions.DEFAULT_MANAGER_
    MODULES`ga qarang -- lekin Telegram ulash HAMMAGA kerak bo'ladigan
    asosiy amal, "sozlama" emas, "profil" harakati)."""
    session = get_session()
    try:
        company_row = session.get(Company, current_user.company_id) if current_user.company_id else None
        return render_template(
            "my_profile.html",
            my_telegram_connected=bool(current_user.telegram_user_id),
            tasks_group_connected=bool(company_row and company_row.tasks_group_id),
        )
    finally:
        session.close()


@app.route("/logout")
@login_required
def logout():
    _end_impersonation_if_any("logout")
    logout_user()
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# Ochiq (o'z-o'zidan) ro'yxatdan o'tish -- 2026-09, foydalanuvchi so'rovi:
# "чтобы люди смогли регистрироваться там... чтобы создавали компанию".
# Ilgari kompaniya FAQAT platforma egasi tomonidan `/companies` orqali
# (qo'lda) yaratilardi -- endi istalgan mehmon shu sahifadan o'zi yangi
# kompaniya va o'ziga admin hisob ochishi mumkin.
#
# Tanlangan tarifga qarab (`plans.py`):
#   - "sinov" -- darhol BEPUL sinov bilan faollashadi, muddati `plans.py`
#     (`PLANS["trial"].period_days`, 2026-09dan -- 5 kun) belgilaydi.
#   - pullik tarif (start/business/unlimited) -- darhol faollashadi, LEKIN
#     to'lov hali kelmagani uchun atigi 3 kunlik "muhlat" (grace) beriladi
#     -- shu muddat ichida admin `/tolov` sahifasidan to'lovni amalga
#     oshirib, platforma egasi tasdiqlagach muddat uzayadi. (Foydalanuvchi
#     bilan kelishilgan qaror: to'liq avtomatik to'lov integratsiyasi hali
#     yo'q, PayMe/Click hozircha QO'LDA tekshiriladi -- xuddi `/companies`
#     orqali qo'lda yaratilgan kompaniyalar kabi.)
# ---------------------------------------------------------------------------
_SIGNUP_GRACE_DAYS = 3


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))

    requested_plan = (request.args.get("plan") or request.form.get("plan") or "trial").strip()
    if requested_plan not in plans.PLAN_ORDER:
        requested_plan = "trial"

    form_values = {
        "company_name": "", "admin_username": "", "admin_full_name": "",
        "email": "", "plan": requested_plan,
    }

    if request.method == "POST":
        company_name = request.form.get("company_name", "").strip()
        admin_username = request.form.get("admin_username", "").strip().lower()
        admin_full_name = request.form.get("admin_full_name", "").strip()
        email = request.form.get("email", "").strip().lower() or None
        password = request.form.get("password", "")
        password2 = request.form.get("password2", "")
        form_values.update({
            "company_name": company_name, "admin_username": admin_username,
            "admin_full_name": admin_full_name, "email": email or "", "plan": requested_plan,
        })

        session = get_session()
        try:
            error = None
            if not company_name:
                error = lang_module.translate("signup.err_company_name", g.lang)
            elif not admin_username or len(admin_username) < 3:
                error = lang_module.translate("signup.err_username_short", g.lang)
            elif not re.fullmatch(r"[a-z0-9_.]+", admin_username):
                error = lang_module.translate("signup.err_username_chars", g.lang)
            elif not password or len(password) < 6:
                error = lang_module.translate("signup.err_password_short", g.lang)
            elif password != password2:
                error = lang_module.translate("signup.err_password_mismatch", g.lang)
            else:
                # `Manager.username` ATAYLAB GLOBAL unique -- login formasi
                # kompaniya tanlashni talab qilmasligi uchun (`_managers_view`
                # bilan bir xil sabab).
                with db.unscoped():
                    username_taken = session.query(Manager).filter_by(username=admin_username).first() is not None
                if username_taken:
                    error = lang_module.translate("signup.err_username_taken", g.lang)
                elif email and session.query(Company).filter_by(email=email).first():
                    error = lang_module.translate("signup.err_email_taken", g.lang)

            if error:
                flash(error, "error")
            else:
                plan_def = plans.get_plan(requested_plan)
                now = dt.datetime.utcnow()
                c = Company(
                    name=company_name, email=email, plan=requested_plan,
                    is_active=True, source="self_signup",
                    paid_until=now + dt.timedelta(days=plan_def.period_days) if plan_def.period_days else now + dt.timedelta(days=_SIGNUP_GRACE_DAYS),
                    # 2026-09 QAYTA ISHLASH (foydalanuvchi: "yaratish
                    # bosgandan keyin, otdelno oyinda chiqib kelsin"):
                    # biznes-profil ENDI shu yerda EMAS -- hisob
                    # yaratilgach, pastdagi redirect uni ALOHIDA qadamga
                    # (`onboarding_business_profile`) yo'naltiradi.
                )
                session.add(c)
                session.commit()

                with db.scoped_as(c.id):  # yangi kompaniya doirasida
                    admin = Manager(
                        username=admin_username, role="admin", company_id=c.id,
                        full_name=admin_full_name or company_name,
                    )
                    admin.set_password(password)
                    session.add(admin)
                    session.commit()
                    db.seed_default_funnel_stages_for_company(c.id)
                    admin_user = ManagerUser(admin)

                _notify_platform_owner(
                    f"🆕 Yangi kompaniya ro'yxatdan o'tdi: \"{company_name}\" "
                    f"(tarif: {plan_def.name}, admin login: {admin_username})."
                )
                login_user(admin_user)
                if requested_plan == "trial":
                    flash(
                        lang_module.translate(
                            "signup.flash_welcome_trial", g.lang,
                            company=company_name, days=plan_def.period_days,
                        ),
                        "success",
                    )
                else:
                    flash(
                        lang_module.translate(
                            "signup.flash_welcome_paid", g.lang,
                            company=company_name,
                            plan_name=plans.localized_plan(plan_def, g.lang).name,
                            grace_days=_SIGNUP_GRACE_DAYS,
                        ),
                        "success",
                    )
                # 2026-09 QAYTA ISHLASH (foydalanuvchi: "biznes ochayotganda,
                # och bo'lgandan keyin, yaratish bosgandan keyin, otdelno
                # oyinda chiqib kelsin va u yerda savollar bo'lsin"): endi
                # to'g'ridan-to'g'ri `connect_accounts`ga EMAS, avval
                # ALOHIDA biznes-profil qadamiga yo'naltiriladi -- o'sha
                # sahifa "Davom etish" (yoki "O'tkazib yuborish") bilan
                # `connect_accounts`ga o'tkazadi (pastda, `onboarding_business_profile`).
                return redirect(url_for("onboarding_business_profile"))
        finally:
            session.close()

    return render_template("signup.html", plans=plans.localized_plan_list(plans.PLAN_LIST, g.lang), form=form_values)


# ---------------------------------------------------------------------------
# Akkaunt ulash (onboarding) -- 2026-09, foydalanuvchi so'rovi: "он сам
# должен подключить свои Instagram и Facebook". `Company.meta_access_token`/
# `meta_ad_account_id`/`meta_page_id`/`ig_business_id` ustunlari ALLAQACHON
# mavjud edi (2026-08 multi-tenant 1-bosqichda tayyorlab qo'yilgan), lekin
# hech qanday sahifa ulardan foydalanmagan edi -- shu sahifa ularni birinchi
# marta to'ldiradi.
#
# MUHIM/CHEKLOV (buni foydalanuvchiga aniq aytish kerak): bu FAQAT
# ma'lumotlarni SAQLAYDI. `meta_api.py`/`orchestrator.py`/`dashboard_data.py`
# hozircha BITTA GLOBAL Meta akkaunt (ENV o'zgaruvchilar) bilan ishlaydi --
# ularni HAR SO'ROV/fon vazifada shu yerda saqlangan TO'G'RI kompaniyaning
# tokenidan foydalanadigan qilib qayta ishlash (Stage 2'ning "eng katta va
# eng xavfli qismi", `db.py`dagi `Company` docstring'iga qarang) ALOHIDA,
# keyingi bosqichda qilinadi -- bu yerda ATAYLAB qo'lda token kiritish
# (haqiqiy "Login with Facebook" OAuth emas) ishlatiladi, chunki OAuth uchun
# Meta App Review kerak (haftalar davom etishi mumkin) va bu hozirgi
# ishlayotgan yagona-akkaunt integratsiyasini xavf ostiga qo'ymasligi kerak.
# ---------------------------------------------------------------------------
@app.route("/connect-accounts", methods=["GET", "POST"])
@login_required
@admin_required
def connect_accounts():
    company = _current_company()
    if company is None:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("dashboard"))
    plan_def = plans.get_plan(company.plan)

    if request.method == "POST":
        session = get_session()
        try:
            conflict = _identifier_conflict(
                company.id,
                telegram_group_id=request.form.get("telegram_group_id"),
                page_id=request.form.get("meta_page_id") if plan_def.can_connect_meta_ads else None,
                ad_account_id=request.form.get("meta_ad_account_id") if plan_def.can_connect_meta_ads else None,
            )
            if conflict:
                flash(conflict, "error")
                return redirect(url_for("connect_accounts"))
            c = session.get(Company, company.id)
            c.ig_business_id = request.form.get("ig_business_id", "").strip() or None
            # 2026-09 multi-tenant (foydalanuvchi so'rovi: "har bir kompaniya
            # o'z guruhiga targeting/lead ma'lumotini olsin"): Telegram guruh
            # ID -- barcha tariflarda mavjud, Meta Ads ulanishidan mustaqil.
            c.telegram_group_id = request.form.get("telegram_group_id", "").strip() or None
            if plan_def.can_connect_meta_ads:
                c.meta_page_id = request.form.get("meta_page_id", "").strip() or None
                c.meta_ad_account_id = request.form.get("meta_ad_account_id", "").strip() or None
                token = request.form.get("meta_access_token", "").strip()
                if token:
                    c.set_meta_access_token(token)
            session.commit()
            flash("Akkaunt ma'lumotlari saqlandi.", "success")
        finally:
            session.close()
        return redirect(url_for("connect_accounts"))

    # 2026-09, foydalanuvchi so'rovi ("CAPI'ni to'liq ishlaydigan qilib,
    # Meta'ga yaxshi leadlarni yuboradigan qilib ber"): dispatch qatlami
    # (`meta_events.py`) va Advanced-sozlash (`connect_meta_manual`, live
    # tekshiruv bilan) ALLAQACHON to'liq ishlagan -- har bir CRM voronka
    # bosqichi (yangi lead / sifatli / sotildi) Meta'ga mos CAPI hodisasi
    # sifatida yuboriladi. Foydalanuvchiga BUNING HAQIQATAN ishlayotganiga
    # ishonch berish uchun yetishmayotgan yagona narsa -- ilova ICHIDA
    # ko'rinadigan tarix edi (avval faqat Meta Events Manager'ning o'zida
    # tekshirish mumkin edi). Shu yerda so'nggi hodisalar + 7 kunlik
    # yig'indi qo'shiladi.
    recent_capi_events = []
    capi_sent_7d = capi_failed_7d = 0
    if plan_def.can_connect_meta_ads:
        session = get_session()
        try:
            since = dt.datetime.utcnow() - dt.timedelta(days=7)
            rows = (
                session.query(MetaEventLog)
                .order_by(MetaEventLog.created_at.desc())
                .limit(15)
                .all()
            )
            recent_capi_events = [{
                "event_name": r.event_name,
                "status": r.status,
                "lead_id": r.lead_id,
                "error": r.safe_error_message,
                "created_at": r.created_at.strftime("%d.%m.%Y %H:%M") if r.created_at else None,
            } for r in rows]
            capi_sent_7d = (
                session.query(MetaEventLog)
                .filter(MetaEventLog.status == "sent", MetaEventLog.created_at >= since)
                .count()
            )
            capi_failed_7d = (
                session.query(MetaEventLog)
                .filter(MetaEventLog.status == "failed", MetaEventLog.created_at >= since)
                .count()
            )
        except Exception:
            logger.exception("CAPI hodisalar tarixini o'qishda xatolik (company_id=%s)", company.id)
        finally:
            session.close()

    return render_template(
        "connect_accounts.html", company=company, plan=plan_def,
        fb_oauth_configured=meta_api.oauth_configured(),
        capi_configured=meta_events.capi_credentials_configured(company),
        manual_capi_configured=bool(company.meta_capi_dataset_id and company.get_meta_capi_token()),
        telegram_bot_username=_get_bot_identity().get("username"),
        recent_capi_events=recent_capi_events,
        capi_sent_7d=capi_sent_7d, capi_failed_7d=capi_failed_7d,
    )


# ---------------------------------------------------------------------------
# Kompaniya biznes profili -- 2026-09 QAYTA ISHLASH (foydalanuvchi so'rovi:
# "biznes ochayotganda... yaratish bosgandan keyin, otdelno oyinda chiqib
# kelsin va u yerda savollar bo'lsin... nastroykaga qo'shimcha joy qo'shish
# kerak... kompaniya ma'lumotlari"). BITTA view ikkita URL/nom bilan
# ishlaydi:
#   - `/xush-kelibsiz/biznes-profili` (endpoint: onboarding_business_profile)
#     -- signup()dan KEYIN avtomatik yo'naltiriladi, "Davom etish"/
#     "O'tkazib yuborish" `connect_accounts`ga olib boradi.
#   - `/sozlamalar/kompaniya-malumotlari` (endpoint: settings_business_profile)
#     -- Sozlamalar bo'limidagi doimiy karta, istalgan vaqt tahrirlash uchun.
# ATAYLAB `@module_required("settings")` EMAS, faqat `@admin_required` --
# "Sinov" tarifida "settings" moduli UMUMAN yo'q (`plans.py`), aks holda
# yangi ro'yxatdan o'tgan (har doim "Sinov"dan boshlaydigan) kompaniya bu
# qadamni UMUMAN o'tolmay qolardi.
# ---------------------------------------------------------------------------
@app.route("/xush-kelibsiz/biznes-profili", methods=["GET", "POST"], endpoint="onboarding_business_profile")
@app.route("/sozlamalar/kompaniya-malumotlari", methods=["GET", "POST"], endpoint="settings_business_profile")
@login_required
@admin_required
def business_profile_view():
    is_onboarding = request.endpoint == "onboarding_business_profile"
    session = get_session()
    try:
        if request.method == "POST":
            _handle_settings_post(session, "set_business_profile")
            if is_onboarding:
                return redirect(url_for("connect_accounts"))
            return redirect(url_for("settings_business_profile"))

        company_row = session.get(Company, current_user.company_id) if current_user.company_id else None
        business_categories_tr = [
            (k, lang_module.translate(f"business_profile.category_{k}", g.lang))
            for k, _ in business_profile.BUSINESS_CATEGORIES
        ]
        business_questions_tr = [
            (
                k,
                lang_module.translate(f"business_profile.question_{k}_label", g.lang),
                lang_module.translate(f"business_profile.question_{k}_placeholder", g.lang),
                lang_module.translate(f"business_profile.question_{k}_helper", g.lang),
            )
            for k, _, _, _ in business_profile.BUSINESS_PROFILE_QUESTIONS
        ]
        return render_template(
            "business_profile_form.html",
            is_onboarding=is_onboarding,
            business_categories=business_categories_tr,
            business_questions=business_questions_tr,
            business_category=(company_row.business_category if company_row else None),
            business_category_note=(company_row.business_category_note if company_row else None),
            business_profile_answers=business_profile.parse_business_profile_answers(
                company_row.business_profile_answers if company_row else None
            ),
        )
    finally:
        session.close()


# ---------------------------------------------------------------------------
# "Marketplace" -- 2026-09, foydalanuvchi ANIQ so'rovi: "sidebar pastida
# marketplace qo'shishimiz kerak, ulanadigan app/servislarni (FB, IG,
# har xil CRM'lar va boshqalar, TG bot guruh) shu yerdan aniq va sodda
# ulash". Bitta joyda: (1) mavjud FB/IG/Telegram ulash (`/connect-accounts`
# ga havola), (2) UNIVERSAL CRM webhook -- chiquvchi va kiruvchi
# (`integrations.py`ga qarang, nega har bir CRM uchun alohida integratsiya
# emas -- universal webhook tanlanganini tushuntiradi).
# ---------------------------------------------------------------------------
@app.route("/marketplace", methods=["GET", "POST"])
@login_required
@admin_required
def marketplace():
    company = _current_company()
    if company is None:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        action = request.form.get("action")
        session = get_session()
        try:
            c = session.get(Company, company.id)
            if action == "set_outgoing":
                new_url = request.form.get("webhook_out_url", "").strip() or None
                had_url_before = bool(c.webhook_out_url)
                c.webhook_out_url = new_url
                c.webhook_out_secret = request.form.get("webhook_out_secret", "").strip() or None
                # 2026-09: qaysi "ilova kartasi" (amoCRM/Bitrix24/Boshqa)
                # orqali sozlanganini eslab qolamiz -- faqat marketplace
                # katalogida to'g'ri karta "ulangan" deb ko'rinishi uchun.
                c.webhook_out_crm_name = (request.form.get("crm_name", "").strip() or None) if new_url else None
                # 2026-09: chiquvchi webhook ENDI birinchi marta sozlanganda
                # (avval bo'sh bo'lib, endi URL kiritilganda) -- BARCHA
                # eski/mavjud lead'lar "allaqachon yuborilgan" deb
                # belgilanadi, shu bilan tashqi CRM'ga birdaniga yuzlab
                # eski lead tushib ketmaydi (`lead_sync.py`dagi backlog
                # mantig'i bilan bir xil g'oya) -- FAQAT shu vaqtdan keyin
                # yaratiladigan YANGI lead'lar yuboriladi.
                if new_url and not had_url_before:
                    now = dt.datetime.utcnow()
                    (
                        session.query(Lead)
                        .filter(Lead.company_id == company.id, Lead.webhook_delivered_at.is_(None))
                        .update({Lead.webhook_delivered_at: now}, synchronize_session=False)
                    )
                if not new_url:
                    c.webhook_out_last_status = None
                    c.webhook_out_last_at = None
                    c.webhook_out_last_error = None
                session.commit()
                flash("Chiquvchi CRM webhook saqlandi." if new_url else "Chiquvchi CRM webhook o'chirildi.", "success")
            elif action == "test_outgoing":
                if not c.webhook_out_url:
                    flash("Avval webhook URL kiriting.", "error")
                else:
                    outcome = integrations.send_test_webhook(c.webhook_out_url, c.webhook_out_secret)
                    if outcome["ok"]:
                        flash("Sinov xabari muvaffaqiyatli yuborildi!", "success")
                    else:
                        flash(f"Sinov xabari yuborilmadi: {outcome['error']}", "error")
            elif action == "regenerate_inbound":
                c.inbound_lead_token = integrations.generate_inbound_token()
                session.commit()
                flash("Kiruvchi webhook manzili yangilandi (eskisi endi ishlamaydi).", "success")
            else:
                flash("Noma'lum amal.", "error")
        finally:
            session.close()
        return redirect(url_for("marketplace"))

    # GET: kiruvchi token hali yo'q bo'lsa -- shu yerda (ko'rsatishdan oldin)
    # avtomatik yaratib qo'yamiz, shunda admin darhol o'z shaxsiy URL'ini
    # ko'radi (alohida "yaratish" tugmasini bosishi shart emas).
    session = get_session()
    try:
        c = session.get(Company, company.id)
        token = integrations.ensure_inbound_token(c)
        session.commit()  # `ensure_inbound_token` yangi token yaratgan bo'lsa ham, yo'q ham -- xavfsiz no-op
        # 2026-09, "hamma integratsiyalani tekshir" so'rovi bo'yicha topilgan
        # o'xshash muammo: bu URL admin tashqi CRM/Zapier'ga QO'LDA
        # ko'chirib qo'yadigan doimiy manzil -- `_external=True` bo'lsa,
        # admin qaysi domendan (onrender.com yoki replix.uz) ko'rayotganiga
        # qarab boshqacha URL ko'rar edi. Facebook OAuth redirect_uri bilan
        # bir xil sababdan (_canonical_external_url(), yuqorida) endi doim
        # bitta barqaror manzil ko'rsatiladi.
        inbound_url = _canonical_external_url("webhook_leads_intake", token=token)
        view = {
            "webhook_out_url": c.webhook_out_url,
            "webhook_out_secret": c.webhook_out_secret,
            "webhook_out_crm_name": c.webhook_out_crm_name,
            "webhook_out_last_status": c.webhook_out_last_status,
            "webhook_out_last_at": c.webhook_out_last_at,
            "webhook_out_last_error": c.webhook_out_last_error,
            "inbound_url": inbound_url,
            "inbound_lead_last_at": c.inbound_lead_last_at,
            "meta_connected": bool(c.meta_page_id and c.meta_access_token),
            "meta_ad_account_name": c.meta_ad_account_name,
            "meta_ad_account_id": c.meta_ad_account_id,
            # 2026-09, foydalanuvchi savoli ("Instagram ni ham ulash kerakmi
            # SMS/xabar kelishi uchun?"): Instagram akkaunt (ig_business_id)
            # va reklama hisobi/sahifa ULANISHI ALOHIDA-ALOHIDA narsa --
            # shu sabab bu yerda alohida ko'rsatiladi (Marketplace'da
            # "ulangan" degan bitta belgi o'rniga aniq nima ulanganini
            # ko'rsatish uchun).
            "ig_connected": bool(c.ig_business_id),
            "telegram_connected": bool(c.telegram_group_id),
            "telegram_group_id": c.telegram_group_id,
        }
    finally:
        session.close()

    return render_template("marketplace.html", company=company, view=view)


@app.route("/api/webhook/leads/<token>", methods=["POST"])
@csrf.exempt  # tashqi CRM/Zapier o'z (URL'dagi) tokeni bilan chaqiradi -- CSRF tokeni yo'q
def webhook_leads_intake(token):
    """2026-09, "Marketplace" KIRUVCHI tomoni -- HAR BIR kompaniyaning
    o'z shaxsiy (taxmin qilib bo'lmaydigan) `token`i orqali autentifikatsiya
    qilinadi, login SHART EMAS (tashqi CRM/Zapier o'zi POST qiladi).
    Xom JSON'ni `integrations.parse_inbound_payload()` moslashtiradi
    (turli kalit nomlari qo'llab-quvvatlanadi), so'ng yangi `Lead` sifatida
    O'SHA (token'ga tegishli) kompaniyaga yoziladi."""
    session = get_session()
    try:
        with db.unscoped():
            company = session.query(Company).filter_by(inbound_lead_token=token).first()
        if company is None or not company.is_active:
            return jsonify({"ok": False, "error": "noto'g'ri yoki eskirgan token"}), 404
        # Qolgan ish FAQAT shu token egasi kompaniya doirasida (fail-closed).
        db.set_current_company_id(company.id)

        data = request.get_json(silent=True) or {}
        parsed = integrations.parse_inbound_payload(data)
        if not parsed["full_name"] and not parsed["phone"]:
            return jsonify({"ok": False, "error": "kamida ism yoki telefon kerak"}), 400

        lead = Lead(
            company_id=company.id,
            source="webhook",
            status="new",
            full_name=parsed["full_name"],
            phone=parsed["phone"],
            phone2=parsed["phone2"],
            email=parsed["email"],
            quality_note=parsed["note"],
            raw_field_data=json.dumps(parsed["raw"], ensure_ascii=False),
        )
        session.add(lead)
        c = session.get(Company, company.id)
        c.inbound_lead_last_at = dt.datetime.utcnow()
        session.commit()
        return jsonify({"ok": True, "lead_id": lead.id})
    except Exception:
        logger.exception("Kiruvchi CRM webhook xatosi (token=%s...)", token[:8])
        session.rollback()
        return jsonify({"ok": False, "error": "ichki xatolik"}), 500
    finally:
        session.close()


def _normalize_oauth_page(p: dict) -> dict:
    ig = (p.get("instagram_business_account") or {}) if isinstance(p.get("instagram_business_account"), dict) else {}
    return {"id": p["id"], "name": p.get("name") or p["id"], "ig": ig.get("id")}


def _normalize_oauth_account(a: dict) -> dict:
    return {"id": a["id"], "name": a.get("name") or a["id"]}


def _run_initial_lead_sync(company_id: int) -> None:
    """`_save_facebook_connection()` muvaffaqiyatli yakunlangach fon
    oqimida chaqiriladi -- to'liq izoh chaqiruv joyida."""
    session = get_session()
    try:
        with db.unscoped():
            company = session.get(Company, company_id)
        if not company:
            return
        with db.scoped_as(company_id):
            lead_sync.sync_once(company=company)
    except Exception:
        logger.exception("Ulanishdan keyingi darhol lead-sinxronizatsiyasida xato (company_id=%s)", company_id)
    finally:
        session.close()


def _identifier_conflict(company_id: int, *, page_id=None, ad_account_id=None, telegram_group_id=None) -> "str | None":
    """Shu Facebook sahifa / reklama hisobi / Telegram guruh BOSHQA kompaniyaga
    allaqachon ulangan bo'lsa -- xato matni (aks holda None). Ikki kompaniya
    bitta sahifa/guruhni ulasa, webhook lidlari va hisobotlar aralashib ketadi."""
    checks = (
        (Company.meta_page_id, page_id, "Bu Facebook sahifasi"),
        (Company.meta_ad_account_id, ad_account_id, "Bu reklama hisobi"),
        (Company.telegram_group_id, telegram_group_id, "Bu Telegram guruhi"),
        (Company.tasks_group_id, telegram_group_id, "Bu Telegram guruhi"),
    )
    session = get_session()
    try:
        with db.unscoped():
            for column, value, label in checks:
                value = str(value).strip() if value else ""
                if not value:
                    continue
                taken = session.query(Company.id).filter(column == value, Company.id != company_id).first()
                if taken:
                    return f"{label} boshqa kompaniyaga ulangan. Avval o'sha kompaniyadan uzing yoki boshqasini tanlang."
    finally:
        session.close()
    return None


def _save_facebook_connection(token: str, page: dict, account: dict | None, *,
                               business: dict | None = None, dataset: dict | None = None,
                               expires_in: int | None = None) -> None:
    """`page`/`account` -- `_normalize_oauth_page()`/`_normalize_oauth_account()`
    formatidagi dict. Xuddi qo'lda-token formasi yozadigan MAYDONLARNI
    yozadi -- shu tufayli Target/SMM/Instagram DM sahifalari OAuth orqali
    ulangan kompaniya uchun ham darhol ishlay boshlaydi.

    2026-09, foydalanuvchi so'rovi ("capi nima bo'lsa hammasini avtomatik
    tugma orqali qiladigan qil"): reklama hisobi (`account`) ulanganda,
    shu hisobga biriktirilgan Meta Pixel ham AVTOMATIK qidirib topiladi va
    saqlanadi -- endi Conversions API (CAPI)ni ishga tushirish uchun
    foydalanuvchi Render'ga qo'lda `META_PIXEL_ID` qo'shishi SHART emas.
    Bir nechta Pixel topilsa -- birinchisi olinadi (MVP soddalashtirish;
    aksariyat reklama hisobida bitta asosiy Pixel bo'ladi). Hech qanday
    Pixel topilmasa (hisobda hali yaratilmagan) -- jim o'tkazib yuboriladi,
    xato tashlanmaydi -- CAPI IXTIYORIY, asosiy ulanishni to'xtatmasligi
    kerak."""
    company = _current_company()
    if company is None:
        return "Kompaniya topilmadi."
    conflict = _identifier_conflict(company.id, page_id=page.get("id"), ad_account_id=(account or {}).get("id"))
    if conflict:
        return conflict
    pixel_id = dataset["id"] if dataset else None
    pixel_name = dataset.get("name") if dataset else None
    if not dataset and account:
        try:
            pixels = meta_api.get_ad_account_pixels(account["id"], token)
            if pixels:
                pixel_id = pixels[0]["id"]
                pixel_name = pixels[0].get("name")
        except Exception:
            logger.exception("Reklama hisobi uchun Pixel qidirishda xatolik (account=%s)", account.get("id"))
    db_session = get_session()
    try:
        c = db_session.get(Company, company.id)
        c.set_meta_access_token(token)
        c.meta_page_id = page["id"]
        c.ig_business_id = page.get("ig")
        # 2026-09, foydalanuvchi so'rovi ("ulangandan buyog'i tushadigan
        # qil"): har (qayta) ulanganda Instagram DM sinxronizatsiyasi shu
        # vaqtdan boshlab hisoblanadi -- `ig_dm_sync.py`/`meta_api.py`ga
        # qarang.
        c.ig_dm_sync_since = dt.datetime.utcnow()
        # 2026-09, JONLI XATO TOPILDI: foydalanuvchi "Facebook bilan qayta
        # ulash"ni necha marta bossa ham, Instagram DM'da "(#230) Requires
        # instagram_manage_messages" xatosi davom etardi -- sabab, YANGI
        # (kengroq scope'li) token bazaga saqlansa ham, `meta_api.py`/
        # `ig_dm_sync.py`dagi process-darajasidagi Page Access Token/IG
        # Business ID keshlari ESKI (torroq ruxsat bilan olingan) natijani
        # cheksiz (server qayta ishga tushmaguncha) qaytarib berardi. Shu
        # Page uchun ikkala keshni ham darhol tozalaymiz -- shu tufayli
        # KEYINGI so'rov YANGI tokendan yangi Page Access Token oladi.
        meta_api.invalidate_page_token_cache(page["id"])
        ig_dm_sync.invalidate_ig_business_id_cache(page["id"])
        # 2026-09, foydalanuvchi so'rovi (item 9 -- webhook arxitekturasi):
        # Page'ni ilovaning webhook'iga "messages" hodisalari uchun obuna
        # qilamiz -- BEST-EFFORT: agar App-darajasidagi Callback URL/Verify
        # Token Meta Dashboard'da hali QO'LDA sozlanmagan bo'lsa, Meta bu
        # so'rovni rad etadi, LEKIN bu asosiy Facebook ulanishini
        # TO'XTATMASLIGI kerak (shuning uchun xato jim yutiladi).
        try:
            # 2026-10: Page tokeni bilan, `messages` + `leadgen` (real-vaqt lidlar).
            meta_api.subscribe_page_to_webhooks(page["id"], token)
        except Exception:
            logger.exception(
                "Instagram webhook: Page'ni obuna qilishda xato (page_id=%s) -- "
                "Meta App Dashboard'da Callback URL/Verify Token sozlanganini tekshiring.",
                page["id"],
            )
        if account:
            c.meta_ad_account_id = account["id"]
            c.meta_ad_account_name = account.get("name")
        if pixel_id:
            c.meta_pixel_id = pixel_id
            c.meta_dataset_name = pixel_name
        if business:
            c.meta_business_id = business.get("id")
            c.meta_business_name = business.get("name")
        c.meta_token_expires_at = (
            dt.datetime.utcnow() + dt.timedelta(seconds=expires_in) if expires_in else None
        )
        c.meta_integration_status = "connected"
        c.meta_last_verified_at = dt.datetime.utcnow()
        db_session.commit()
        connected_company_id = c.id
    finally:
        db_session.close()

    # 2026-09, foydalanuvchi so'rovi ("facebook meta ulansa ... yangilarni
    # tortib olishni boshlasin avtomatik"): lead-sinxronizatsiya kursori
    # birinchi ishga tushishda "hozir"ga o'rnatiladi (eski tarixni ommaviy
    # tortib olmaslik uchun, `lead_sync.py`ga qarang) -- shu kursorni
    # ULANGAN ZAHOTI o'rnatish uchun DARHOL (15 daqiqalik cron navbatini
    # kutmasdan) fon oqimida bitta sinxronizatsiya ishga tushiriladi. Aks
    # holda ulanish bilan birinchi cron ishga tushishi orasidagi (eng
    # ko'pi bilan 15 daqiqalik) oynada kelgan har qanday lead kursor hali
    # yo'qligi sababli umuman kuzatilmay qolib ketishi mumkin edi.
    threading.Thread(target=_run_initial_lead_sync, args=(connected_company_id,), daemon=True).start()
    return None


# ---------------------------------------------------------------------------
# Facebook OAuth ("bitta tugma bilan ulash") -- 2026-09, foydalanuvchi
# so'rovi: "boshqa kompaniyalar bitta tugma bilan o'z Facebook'iga kirib,
# reklama hisoblarini ulasin". `meta_api.py`dagi OAuth bo'limining katta
# izohiga qarang -- bu FAQAT `META_APP_ID`/`META_APP_SECRET` Render'da
# sozlangan bo'lsa ko'rinadi (`connect_accounts.html`da shart bilan
# ko'rsatiladi); sozlanmagan bo'lsa eski qo'lda-token forma yagona yo'l
# bo'lib qolaveradi -- hozirgi ishlayotgan integratsiya xavf ostida qolmaydi.
# ---------------------------------------------------------------------------

@app.route("/connect-accounts/facebook/start")
@login_required
@admin_required
def connect_facebook_start():
    if not meta_api.oauth_configured():
        flash("Facebook orqali ulash hali sozlanmagan (server tomonida META_APP_ID/META_APP_SECRET yo'q).", "error")
        return redirect(url_for("connect_accounts"))
    company = _current_company()
    plan_def = plans.get_plan(company.plan) if company else None
    include_ads = bool(plan_def and plan_def.can_connect_meta_ads)

    state = secrets.token_urlsafe(24)
    flask_session["fb_oauth_state"] = state
    flask_session["fb_oauth_include_ads"] = include_ads
    redirect_uri = _canonical_external_url("connect_facebook_callback")
    return redirect(meta_api.oauth_dialog_url(redirect_uri, state, include_ads_scope=include_ads))


@app.route("/connect-accounts/facebook/callback")
@login_required
@admin_required
def connect_facebook_callback():
    error = request.args.get("error_description") or request.args.get("error")
    if error:
        flash(f"Facebook ulanishi bekor qilindi: {error}", "error")
        return redirect(url_for("connect_accounts"))

    expected_state = flask_session.pop("fb_oauth_state", None)
    state = request.args.get("state")
    if not state or not expected_state or state != expected_state:
        flash("Xavfsizlik tekshiruvi mos kelmadi -- qaytadan urinib ko'ring.", "error")
        return redirect(url_for("connect_accounts"))

    code = request.args.get("code")
    if not code:
        flash("Facebook kod qaytarmadi -- qaytadan urinib ko'ring.", "error")
        return redirect(url_for("connect_accounts"))

    include_ads = flask_session.pop("fb_oauth_include_ads", False)
    redirect_uri = _canonical_external_url("connect_facebook_callback")
    try:
        short_token = meta_api.oauth_exchange_code(code, redirect_uri)
        long_token, expires_in = meta_api.oauth_exchange_long_lived(short_token)
        pages = [_normalize_oauth_page(p) for p in meta_api.oauth_list_pages(long_token)]
        businesses: list[dict] = []
        fallback_accounts: list[dict] = []
        business_assets: dict = {}
        if include_ads:
            businesses = [{"id": b["id"], "name": b.get("name") or b["id"]} for b in meta_api.oauth_list_businesses(long_token)]
            fallback_accounts = [_normalize_oauth_account(a) for a in meta_api.oauth_list_ad_accounts(long_token)]
            # Har bir Business Portfolio uchun UNGA tegishli reklama hisobi/
            # Dataset ro'yxatini OLDINDAN olib qo'yamiz (kichik hajm --
            # odatda 1-3 ta Business, har birida bir nechta hisob) -- shu
            # tufayli tanlov ekranida Business tanlanganda YANGI server
            # so'rovi kerak bo'lmaydi (oddiy JS bilan mos ro'yxat ko'rsatiladi).
            for b in businesses:
                try:
                    accts = [_normalize_oauth_account(a) for a in meta_api.oauth_list_ad_accounts_for_business(b["id"], long_token)]
                except Exception:
                    accts = []
                try:
                    pixels = [{"id": p["id"], "name": p.get("name") or p["id"]} for p in meta_api.get_business_pixels(b["id"], long_token)]
                except Exception:
                    pixels = []
                business_assets[b["id"]] = {"accounts": accts, "pixels": pixels}
    except meta_api.MetaAPIError as e:
        logger.exception("Facebook OAuth: token/ro'yxat olishda xato")
        flash(f"Facebook'dan ma'lumot olishda xatolik: {meta_api.safe_error_message(e)}", "error")
        return redirect(url_for("connect_accounts"))
    except Exception:
        logger.exception("Facebook OAuth: kutilmagan xatolik")
        flash("Facebook bilan bog'lanishda kutilmagan xatolik yuz berdi -- qaytadan urinib ko'ring.", "error")
        return redirect(url_for("connect_accounts"))

    if not pages:
        flash("Facebook hisobingizda siz administrator bo'lgan sahifa topilmadi -- avval Facebook Page yarating (yoki unga administrator bo'ling).", "error")
        return redirect(url_for("connect_accounts"))

    # 2026-09, foydalanuvchi so'rovi ("avtomaticheskiy ulanib ketmayapti...
    # avtomaticheskiy ulanishni to'g'irlagandik-ku, buzilib ketibdi"):
    # ILGARI reklama scope so'ralganda (`include_ads=True`) tanlov ekrani
    # HAR DOIM ko'rsatilardi -- hatto atigi BITTA Business/sahifa/reklama
    # hisobi/Pixel bo'lganda ham (bunday holatda haqiqatan tanlaydigan
    # HECH NARSA yo'q, tugma ortiqcha bosqich edi). Endi: agar HAR BIR
    # darajada (sahifa, Business, reklama hisobi, Pixel) AYNAN bitta yoki
    # nolta nomzod bo'lsa -- BARCHASI (topilgan HAMMASI) avtomatik saqlanadi,
    # foydalanuvchiga hech narsa ko'rsatilmaydi. Tanlov ekrani FAQAT
    # haqiqiy noaniqlik bo'lganda (masalan 2+ Business Portfolio yoki 2+
    # reklama hisobi) ko'rsatiladi -- o'shanda tasodifan noto'g'ri hisobni
    # "birinchisi" deb avtomatik tanlash xavfli bo'lardi.
    if len(pages) == 1:
        if not include_ads:
            err = _save_facebook_connection(long_token, pages[0], None, expires_in=expires_in)
            if err:
                flash(err, "error")
                return redirect(url_for("connect_accounts"))
            flash("Facebook/Instagram hisobingiz muvaffaqiyatli ulandi.", "success")
            return redirect(url_for("connect_accounts"))

        single_business = businesses[0] if len(businesses) == 1 else None
        if len(businesses) <= 1:
            accounts_pool = business_assets.get(single_business["id"], {}).get("accounts") if single_business else fallback_accounts
            pixels_pool = business_assets.get(single_business["id"], {}).get("pixels") if single_business else []
            if len(accounts_pool or []) <= 1:
                chosen_account = accounts_pool[0] if accounts_pool else None
                chosen_dataset = pixels_pool[0] if len(pixels_pool or []) == 1 else None
                err = _save_facebook_connection(
                    long_token, pages[0], chosen_account,
                    business=single_business, dataset=chosen_dataset, expires_in=expires_in,
                )
                if err:
                    flash(err, "error")
                    return redirect(url_for("connect_accounts"))
                flash("Facebook/Instagram/reklama hisobingiz to'liq avtomatik ulandi.", "success")
                return redirect(url_for("connect_accounts"))

    # Token/ro'yxatlar vaqtinchalik (tanlov yakunlanguncha) cookie-sessiyada
    # saqlanadi -- admin darhol tanlab yakunlaydi, uzoq turmaydi.
    flask_session["fb_oauth_token"] = long_token
    flask_session["fb_oauth_expires_in"] = expires_in
    flask_session["fb_oauth_pages"] = pages
    flask_session["fb_oauth_businesses"] = businesses
    flask_session["fb_oauth_business_assets"] = business_assets
    flask_session["fb_oauth_accounts"] = fallback_accounts
    return redirect(url_for("connect_facebook_choose"))


@app.route("/connect-accounts/facebook/choose", methods=["GET", "POST"])
@login_required
@admin_required
def connect_facebook_choose():
    pages = flask_session.get("fb_oauth_pages")
    fallback_accounts = flask_session.get("fb_oauth_accounts") or []
    businesses = flask_session.get("fb_oauth_businesses") or []
    business_assets = flask_session.get("fb_oauth_business_assets") or {}
    token = flask_session.get("fb_oauth_token")
    expires_in = flask_session.get("fb_oauth_expires_in")
    if not pages or not token:
        flash("Facebook ulanish jarayoni tugagan -- qaytadan boshlang.", "error")
        return redirect(url_for("connect_accounts"))

    if request.method == "POST":
        page_id = request.form.get("page_id")
        business_id = request.form.get("business_id") or None
        account_id = request.form.get("ad_account_id") or None
        dataset_id = request.form.get("dataset_id") or None

        chosen_page = next((p for p in pages if p["id"] == page_id), None)
        if not chosen_page:
            flash("Sahifa tanlanmadi.", "error")
            return redirect(url_for("connect_facebook_choose"))

        chosen_business = next((b for b in businesses if b["id"] == business_id), None) if business_id else None
        assets = business_assets.get(business_id, {}) if business_id else {}
        available_accounts = assets.get("accounts") or (fallback_accounts if not business_id else [])
        available_pixels = assets.get("pixels") or []
        chosen_account = next((a for a in available_accounts if a["id"] == account_id), None) if account_id else None
        chosen_dataset = next((p for p in available_pixels if p["id"] == dataset_id), None) if dataset_id else None

        err = _save_facebook_connection(
            token, chosen_page, chosen_account,
            business=chosen_business, dataset=chosen_dataset, expires_in=expires_in,
        )
        if err:
            flash(err, "error")
            return redirect(url_for("connect_facebook_choose"))
        for key in ("fb_oauth_token", "fb_oauth_expires_in", "fb_oauth_pages", "fb_oauth_accounts", "fb_oauth_businesses", "fb_oauth_business_assets"):
            flask_session.pop(key, None)
        flash("Facebook/Instagram hisobingiz muvaffaqiyatli ulandi.", "success")
        return redirect(url_for("connect_accounts"))

    return render_template(
        "connect_facebook_choose.html",
        pages=pages, businesses=businesses, business_assets=business_assets, fallback_accounts=fallback_accounts,
    )


# ---------------------------------------------------------------------------
# Meta ulanishini boshqarish -- Test/Disconnect/Advanced(Manual) -- 2026-09,
# "production-ready Meta Ads + CAPI integration" so'rovi. Uchalasi ham
# admin-only, hech qachon HAQIQIY tokenni HTML/logga chiqarmaydi (faqat
# `meta_api.safe_error_message()` orqali tozalangan xabar).
# ---------------------------------------------------------------------------

@app.route("/connect-accounts/meta/test", methods=["POST"])
@login_required
@admin_required
def connect_meta_test():
    company = _current_company()
    if company is None:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("connect_accounts"))

    token, dataset_id = meta_events._resolve_capi_credentials(company)
    if not (token and dataset_id) or not meta_api.is_capi_configured(pixel_id=dataset_id, access_token=token):
        flash("Meta hali ulanmagan -- avval Facebook orqali ulang yoki Advanced sozlamalardan Dataset ID/CAPI token kiriting.", "error")
        return redirect(url_for("connect_accounts"))

    test_event_code = request.form.get("test_event_code", "").strip() or None
    session = get_session()
    try:
        c = session.get(Company, company.id)
        try:
            result = meta_api.send_conversion_event(
                "Lead",
                external_id=f"test-{company.id}",
                event_id=f"test-{company.id}-{int(time.time())}",
                pixel_id=dataset_id,
                access_token=token,
                test_event_code=test_event_code,
            )
            if result is None:
                flash("Test hodisasi yuborilmadi -- moslashtiradigan (test) ma'lumot yetarli emas.", "error")
            else:
                c.meta_last_verified_at = dt.datetime.utcnow()
                if c.meta_integration_status == "reauth_required":
                    c.meta_integration_status = "connected"
                session.commit()
                flash("Test hodisasi Meta'ga muvaffaqiyatli yuborildi -- Events Manager -> Test events bo'limida tekshiring.", "success")
        except meta_api.MetaAPIError as e:
            if meta_api.is_token_expired_error(e):
                c.meta_integration_status = "reauth_required"
                session.commit()
            logger.exception("Meta test hodisasini yuborishda xatolik (company_id=%s)", company.id)
            flash(f"Test hodisasini yuborishda xatolik: {meta_api.safe_error_message(e)}", "error")
        except Exception:
            logger.exception("Meta test hodisasini yuborishda kutilmagan xatolik (company_id=%s)", company.id)
            flash("Meta bilan bog'lanishda kutilmagan xatolik yuz berdi.", "error")
    finally:
        session.close()
    return redirect(url_for("connect_accounts"))


@app.route("/connect-accounts/meta/disconnect", methods=["POST"])
@login_required
@admin_required
def connect_meta_disconnect():
    company = _current_company()
    if company is None:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("connect_accounts"))

    session = get_session()
    try:
        c = session.get(Company, company.id)
        token = c.get_meta_access_token()
        if token:
            try:
                meta_api.oauth_revoke(token)
            except Exception:
                logger.exception("Meta ruxsatlarini bekor qilishda xatolik (best-effort, company_id=%s)", company.id)
        c.disconnect_meta()
        session.commit()
        flash("Meta ulanishi uzildi -- endi hech qanday ma'lumot Meta'ga yuborilmaydi.", "success")
    finally:
        session.close()
    return redirect(url_for("connect_accounts"))


@app.route("/connect-accounts/meta/manual", methods=["POST"])
@login_required
@admin_required
def connect_meta_manual():
    company = _current_company()
    if company is None:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("connect_accounts"))

    dataset_id = request.form.get("dataset_id", "").strip()
    capi_token = request.form.get("capi_access_token", "").strip()
    if not dataset_id or not capi_token:
        flash("Dataset ID va CAPI Access Token ikkalasi ham majburiy.", "error")
        return redirect(url_for("connect_accounts"))

    # XAVFSIZLIK (foydalanuvchi talabi -- "Validates before saving"):
    # saqlashdan OLDIN Meta'ning O'ZIGA haqiqiy so'rov yuborib, dataset
    # ID/token to'g'riligini tekshiramiz -- noto'g'ri qiymat HECH QACHON
    # bazaga yozilmaydi.
    try:
        meta_api.verify_dataset_credentials(dataset_id, capi_token)
    except meta_api.MetaAPIError as e:
        flash(f"Dataset ID/CAPI token tekshiruvdan o'tmadi: {meta_api.safe_error_message(e)}", "error")
        return redirect(url_for("connect_accounts"))
    except Exception:
        logger.exception("Manual CAPI tekshiruvida kutilmagan xatolik (company_id=%s)", company.id)
        flash("Meta bilan bog'lanishda kutilmagan xatolik yuz berdi -- birozdan keyin qaytadan urinib ko'ring.", "error")
        return redirect(url_for("connect_accounts"))

    session = get_session()
    try:
        c = session.get(Company, company.id)
        c.meta_capi_dataset_id = dataset_id
        c.set_meta_capi_token(capi_token)
        if c.meta_integration_status in (None, "disconnected", "reauth_required"):
            c.meta_integration_status = "connected"
        c.meta_last_verified_at = dt.datetime.utcnow()
        session.commit()
        flash("Advanced (qo'lda) CAPI ulanishi saqlandi.", "success")
    finally:
        session.close()
    return redirect(url_for("connect_accounts"))


@app.route("/connect-accounts/telegram/test", methods=["POST"])
@login_required
@admin_required
def connect_telegram_test():
    """2026-09 multi-tenant (foydalanuvchi so'rovi: "har bir kompaniya o'z
    guruhiga targeting/lead ma'lumotini olsin"): kompaniya admin saqlagan
    `telegram_group_id`ga HAQIQIY test xabari yuborib, guruh ID to'g'ri
    kiritilganini (bot o'sha guruhga qo'shilganini) tasdiqlaydi -- `tg_send()`
    xatoni jim yutib yuboradi, shuning uchun bu yerda `tg_send_checked()`
    ishlatiladi, Telegram'ning o'zi qaytargan `ok`/`description`ga qarab."""
    company = _current_company()
    if company is None:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("connect_accounts"))

    raw_group_id = (company.telegram_group_id or "").strip()
    if not raw_group_id:
        flash("Avval Telegram guruh ID kiritib saqlang.", "error")
        return redirect(url_for("connect_accounts"))

    try:
        chat_id = int(raw_group_id)
    except (TypeError, ValueError):
        flash("Telegram guruh ID noto'g'ri formatda -- faqat raqam (odatda manfiy) bo'lishi kerak.", "error")
        return redirect(url_for("connect_accounts"))

    result = tg_send_checked(
        chat_id,
        f"✅ Test xabari -- \"{company.name}\" kompaniyasi shu guruhga ulandi. "
        "Targeting/xarajat va CPL avtomatik pauza ogohlantirishlari endi shu yerga yuboriladi.",
    )
    if result["ok"]:
        flash("Test xabari muvaffaqiyatli yuborildi -- guruh to'g'ri sozlangan.", "success")
    else:
        flash(
            f"Test xabari yuborilmadi: {result['error']}. Botni shu guruhga qo'shganingizni "
            "va guruh ID to'g'ri (/groupid buyrug'i bilan olingan) ekanini tekshiring.",
            "error",
        )
    return redirect(url_for("connect_accounts"))


@app.route("/connect-accounts/telegram/personal-link", methods=["POST"])
@login_required
@admin_required
def connect_telegram_personal_link():
    """2026-09, foydalanuvchi so'rovi ("telegram ulashni bosgandan keyin,
    avtomaticheskiy telegramga kirib, botga kirib startni bossa..."):
    bir martalik token yaratib, adminni to'g'ridan-to'g'ri botning shaxsiy
    chatiga (`?start=<token>`) yo'naltiradi -- u yerda /start bosilishi
    bilanoq (`_consume_telegram_link_token`) shu adminning `Manager.
    telegram_user_id`si AVTOMATIK to'ldiriladi, hech qanday ID qo'lda
    kiritilmaydi. Bu ESKI (`/id` orqali ID'ni ko'rib, "Menejerlar"
    bo'limiga qo'lda kiritish) yo'lni ALMASHTIRMAYDI -- shunchaki qo'shimcha,
    osonroq yo'l."""
    company = _current_company()
    if company is None:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("connect_accounts"))
    bot_username = _get_bot_identity().get("username")
    if not bot_username:
        flash("Telegram bot hozircha sozlanmagan -- administratorga murojaat qiling.", "error")
        return redirect(url_for("connect_accounts"))
    token = secrets.token_urlsafe(18)
    kv_store.set_json(f"tg_link_token:{token}", {
        "kind": "personal",
        "company_id": company.id,
        "manager_id": current_user.id,
        "created_at": dt.datetime.utcnow().isoformat(),
    })
    return redirect(f"https://t.me/{bot_username}?start={token}")


@app.route("/connect-accounts/telegram/group-link", methods=["POST"])
@login_required
@admin_required
def connect_telegram_group_link():
    """`connect_telegram_personal_link`ga o'xshash, lekin `?startgroup=`
    chuqur havolasi orqali -- Telegram foydalanuvchiga o'zining "guruh
    tanlash" ekranini ko'rsatadi, guruh tanlanib tasdiqlangach bot o'sha
    GURUHGA qo'shiladi va `/start <token>` xabarini O'SHA guruhdan oladi
    -- shuning uchun `Company.telegram_group_id` (eski qo'lda `/groupid`
    orqali ID ko'chirib-joylashtirish o'rniga) avtomatik to'ldiriladi."""
    company = _current_company()
    if company is None:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("connect_accounts"))
    bot_username = _get_bot_identity().get("username")
    if not bot_username:
        flash("Telegram bot hozircha sozlanmagan -- administratorga murojaat qiling.", "error")
        return redirect(url_for("connect_accounts"))
    token = secrets.token_urlsafe(18)
    kv_store.set_json(f"tg_link_token:{token}", {
        "kind": "group",
        "company_id": company.id,
        "created_at": dt.datetime.utcnow().isoformat(),
    })
    return redirect(f"https://t.me/{bot_username}?startgroup={token}")


@app.route("/sozlamalar/telegram/shaxsiy-ulash", methods=["POST"])
@login_required
def settings_connect_telegram_personal():
    """2026-09, foydalanuvchi so'rovi ("menejerlar akkauntini nastroyka
    degan joyi yo'q... o'zini telegramni avtomaticheski ulashi mumkin
    bo'lsin"): `connect_telegram_personal_link` bilan BIR XIL mantiq
    (bir martalik token + `?start=` chuqur havola), lekin FAQAT admin
    emas -- HAR QANDAY tizimga kirgan menejer o'zining shaxsiy Telegram
    hisobini shu yerdan ulay oladi. Muvaffaqiyatsiz bo'lsa (yoki xato
    bo'lsa) `/sozlamalar/umumiy`ga qaytariladi -- oddiy menejer
    `/connect-accounts` (admin-only) sahifasini ko'ra olmaydi."""
    company = _current_company()
    if company is None:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("settings_general"))
    bot_username = _get_bot_identity().get("username")
    if not bot_username:
        flash("Telegram bot hozircha sozlanmagan -- administratorga murojaat qiling.", "error")
        return redirect(url_for("settings_general"))
    token = secrets.token_urlsafe(18)
    kv_store.set_json(f"tg_link_token:{token}", {
        "kind": "personal",
        "company_id": company.id,
        "manager_id": current_user.id,
        "created_at": dt.datetime.utcnow().isoformat(),
    })
    return redirect(f"https://t.me/{bot_username}?start={token}")


@app.route("/sozlamalar/telegram/vazifalar-guruhi-ulash", methods=["POST"])
@login_required
def settings_connect_telegram_tasks_group():
    """"Vazifalar guruhi" (2026-09, foydalanuvchi so'rovi) -- HAR QANDAY
    menejer (nafaqat admin) botni yangi/mavjud Telegram guruhga qo'shib,
    shu guruhni kompaniyaning umumiy `Company.tasks_group_id`siga
    bog'lay oladi (bir martalik token + `?startgroup=`, xuddi asosiy
    guruh-ulash kabi). Bu guruh KELAJAKDA bot-so'rovnoma (menejerlardan
    lid holati haqida so'rab-surishtirish) uchun ishlatiladi; hozircha
    qayta aloqa eslatmalari ham shu guruhga (agar ulangan bo'lsa) boradi."""
    company = _current_company()
    if company is None:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("settings_general"))
    bot_username = _get_bot_identity().get("username")
    if not bot_username:
        flash("Telegram bot hozircha sozlanmagan -- administratorga murojaat qiling.", "error")
        return redirect(url_for("settings_general"))
    token = secrets.token_urlsafe(18)
    kv_store.set_json(f"tg_link_token:{token}", {
        "kind": "tasks_group",
        "company_id": company.id,
        "created_at": dt.datetime.utcnow().isoformat(),
    })
    return redirect(f"https://t.me/{bot_username}?startgroup={token}")


# ---------------------------------------------------------------------------
# SEO -- 2026-09, foydalanuvchi so'rovi ("одон человек в поиск ввёл Replic,
# надо вывести наш сайт первым"): Google'ga saytni to'g'ri indekslashga
# yordam beruvchi ikkita standart fayl. E'TIBOR: bu ikkovi Google'da
# BIRINCHI chiqishni KAFOLATLAMAYDI -- lekin brend nomi ("Replix") kabi
# past-raqobatli so'rov uchun to'g'ri indekslash odatda YETARLI bo'ladi.
# Umumiy so'z (masalan "Instagram") bo'yicha 1-o'ринга chiqish esa texnik
# SEO bilan emas, faqat uzoq muddatli kontent/reklama bilan erishiladi --
# buni halol aytish kerak.
# ---------------------------------------------------------------------------

# 2026-09, foydalanuvchi so'rovi ("rasimdi joyg haliyam logo chiqmapti"):
# Google SERP'dagi kichik icon (va ba'zi eski crawler/vositalar) ko'pincha
# domenning ILDIZIDAGI an'anaviy `/favicon.ico` manzilini TEKSHIRADI --
# `<link rel="icon">` teglariga qaramay. Bu fayl ALLAQACHON `static/`
# papkasida mavjud va valid (tekshirildi -- 3-icon ICO, 16x16+32x32 PNG
# ichida), lekin unga FAQAT `/static/favicon.ico` orqali kirish mumkin edi,
# `/favicon.ico`ning o'zi 404 qaytarardi. Endi ikkalasi ham ishlaydi.
@app.route("/favicon.ico")
def favicon_ico():
    return send_from_directory(app.static_folder, "favicon.ico", mimetype="image/vnd.microsoft.icon")


@app.route("/robots.txt")
def robots_txt():
    lines = [
        "User-agent: *",
        "Allow: /",
        "Disallow: /companies",
        "Disallow: /managers",
        "Disallow: /leads",
        "Disallow: /sozlamalar",
        "Disallow: /individual-tekshirish",
        "Disallow: /target",
        "Disallow: /smm",
        "Disallow: /instagram-xabarlar",
        "Disallow: /tolov",
        "Disallow: /connect-accounts",
        f"Sitemap: {request.url_root.rstrip('/')}/sitemap.xml",
    ]
    return Response("\n".join(lines) + "\n", mimetype="text/plain")


@app.route("/sitemap.xml")
def sitemap_xml():
    base = request.url_root.rstrip('/')
    # 2026-09, SEO/AEO tuzatish: foydalanuvchi so'rovi ("ai qidirganda ideal
    # chiqishi uchun"). Ilgari /login va /signup shu yerda '/' bilan barobar
    # "public" sahifa sifatida ko'rsatilardi -- bu ikkalasi mahsulot haqida
    # HECH QANDAY tavsif bermaydi (faqat forma), lekin sitemap'da bosh sahifa
    # bilan bir xil "og'irlikda" turgani va navigatsiyada har doim ko'rinib
    # turishi Google'ga ularni ba'zan bosh sahifadan ko'ra "muhimroq" deb
    # tanlashga turtki bergan bo'lishi mumkin edi (natijada qidiruvda "Kirish
    # — Replix" sarlavhasi chiqqan, mahsulot tavsifisiz). Endi sitemap'da
    # FAQAT haqiqiy tavsif beruvchi sahifalar qoladi; /login va /signup esa
    # o'zlarida <meta name="robots" content="noindex"> orqali alohida
    # chiqarib tashlanadi (pastga qarang: login.html/signup.html).
    public_paths = ["/", "/tariflar", "/maxfiylik-siyosati", "/malumotlarni-ochirish"]
    entries = "\n".join(
        f"  <url><loc>{base}{p}</loc></url>" for p in public_paths
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{entries}\n"
        "</urlset>\n"
    )
    return Response(xml, mimetype="application/xml")


# ---------------------------------------------------------------------------
# Maxfiylik siyosati va ma'lumotlarni o'chirish -- 2026-09, Meta App
# Dashboard'ning "Publish" (App Review/Go Live) sahifasida ilovani chop
# etish uchun talab qilingan ikkita majburiy havola: "Privacy policy URL"
# va "Data deletion URL". Ikkalasi ham ochiq (login TALAB QILINMAYDI) --
# Meta'ning o'z tekshiruv jarayoni ham, oddiy mehmon ham ochib ko'ra olishi
# shart, aks holda ilova "Live" holatiga o'tkazilmaydi va real webhook
# ma'lumotlari (Instagram/Facebook DM) hech qachon kelmaydi (faqat
# qo'lda yuborilgan test xabarlar keladi).
# ---------------------------------------------------------------------------
@app.route("/maxfiylik-siyosati")
def privacy_policy():
    return render_template("privacy_policy.html")


@app.route("/malumotlarni-ochirish")
def data_deletion():
    return render_template("data_deletion.html")


@app.route("/qollanma")
def guide_page():
    """PLAN 7-bosqich: ochiq (mehmon ham ko'radi) qadamma-qadam qo'llanma.
    Kirgan foydalanuvchiga har bo'limda ilovadagi tegishli sahifaga tugma."""
    texts, sections = guide_content.sections_for(g.lang, plans.PLANS["trial"].period_days or 7)
    if not meta_api.ads_management_enabled():
        # Reklama boshqaruvi o'chirilgan -- Avtopilot bo'limi qo'llanmada ko'rsatilmaydi.
        sections = [sec for sec in sections if not _is_ads_management_endpoint(sec.get("endpoint"))]
    for sec in sections:
        try:
            sec["url"] = url_for(sec["endpoint"]) if current_user.is_authenticated else None
        except Exception:  # noqa: BLE001 -- endpoint bo'lmasa tugma ko'rsatilmaydi
            sec["url"] = None
    return render_template("guide.html", texts=texts, sections=sections)


# ---------------------------------------------------------------------------
# Tariflar (narxlar) -- ochiq (mehmon ham ko'ra oladi) taqqoslash sahifasi.
# ---------------------------------------------------------------------------
@app.route("/tariflar")
def pricing():
    current_plan_key = None
    if current_user.is_authenticated:
        company = _current_company()
        current_plan_key = company.plan if company else None
    return render_template(
        "pricing.html", plans=plans.localized_plan_list(plans.PLAN_LIST, g.lang), current_plan_key=current_plan_key,
        feature_matrix=plans.feature_matrix_for_lang(g.lang),
    )


# ---------------------------------------------------------------------------
# To'lov -- 2026-09, foydalanuvchi so'rovi: PayMe orqali qo'lda tekshiriladi
# (hozircha). Admin shu sahifada o'z YAGONA identifikatsiya kodini (to'lov
# izohiga yozib yuborishi kerak bo'lgan) ko'radi -- platforma egasi PayMe
# kartasiga tushgan pulni shu kod bilan solishtirib, `/companies/<id>/edit`
# sahifasida "+30 kunga uzaytirish" tugmasini bosadi (bugungi kabi, faqat
# endi mijozning O'ZI qaysi tarifni xohlashini shu sahifadan bildiradi).
#
# KEYINGI BOSQICH (foydalanuvchi so'radi, lekin HALI amalga oshirilmadi --
# aniq texnik ma'lumot kerak): PayMe kartasiga kelgan to'lov bildirishnomasi
# Telegram kanaliga forward qilinsa, bot shu kanalni o'qib, summani va
# pastdagi kodni solishtirib, kompaniyani AVTOMATIK faollashtirishi mumkin.
# Buning uchun kerak: (1) Telegram bot tokeni, (2) shu kanalning chat ID'si,
# (3) PayMe bildirishnoma xabarining ANIQ matn shabloni (summani/kartani
# undan ajratib olish uchun). Bular berilgach, alohida `payme_watcher.py`
# fon vazifasi sifatida qo'shiladi.
# ---------------------------------------------------------------------------
@app.route("/tolov", methods=["GET", "POST"])
@login_required
@admin_required
def payment_page():
    company = _current_company()
    if company is None:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        action = request.form.get("action", "choose_plan")
        if action == "mark_paid":
            # 2026-09, foydalanuvchi so'rovi ("если он нажал заплатить...
            # активируя этот аккаунт"): TO'LIQ avtomatik faollashtirish
            # hali yo'q (yuqoridagi izohga qarang) -- lekin bu tugma
            # kamida platforma egasiga DARHOL Telegram orqali xabar
            # beradi, shunda qo'lda tasdiqlash tezroq bo'ladi.
            _notify_platform_owner(
                f"💳 To'lov xabari: \"{company.name}\" (RPX-{company.id:04d}) "
                f"\"{plans.get_plan(company.plan).name}\" tarifi uchun to'ladim dedi. "
                f"Tekshirib, /companies orqali faollashtiring."
            )
            flash(lang_module.translate("payment.mark_paid_flash", g.lang), "success")
            return redirect(url_for("payment_page"))

        selected = request.form.get("plan", "").strip()
        if selected in plans.PLAN_ORDER and selected != "trial":
            session = get_session()
            try:
                c = session.get(Company, company.id)
                c.plan = selected
                session.commit()
                flash(
                    lang_module.translate(
                        "payment.plan_chosen_flash", g.lang,
                        name=plans.localized_plan(plans.get_plan(selected), g.lang).name,
                    ),
                    "success",
                )
            finally:
                session.close()
        return redirect(url_for("payment_page"))

    payme_card = os.environ.get("PAYME_CARD_NUMBER", "").strip()
    payme_card_holder = os.environ.get("PAYME_CARD_HOLDER", "").strip()
    payment_ref = f"RPX-{company.id:04d}"
    return render_template(
        "payment.html", company=company, plan=plans.localized_plan(plans.get_plan(company.plan), g.lang),
        plans=plans.localized_plan_list(plans.PAID_PLAN_LIST, g.lang), payme_card=payme_card,
        payme_card_holder=payme_card_holder, payment_ref=payment_ref,
        payme_subscribe_configured=payme_subscribe.is_configured(),
        payme_card_masked=company.payme_card_masked,
        payme_card_pending=bool(company.payme_card_pending_token),
        payme_autopay_enabled=company.payme_autopay_enabled,
    )


# ---------------------------------------------------------------------------
# Payme SUBSCRIBE API -- 2026-09, foydalanuvchi so'rovi: oylik obuna to'lovini
# mijoz kartasidan AVTOMATIK yechib olish (`payme_subscribe.py`ga qarang --
# to'liq oqim tavsifi va PCI-DSS eslatmasi shu yerda). Haqiqiy oylik
# hisob-kitob `scheduler.job_payme_autopay()`da; bu routelar FAQAT kartani
# BOG'LASH/TASDIQLASH/O'CHIRISH uchun.
# ---------------------------------------------------------------------------
@app.route("/tolov/karta/boglash", methods=["POST"])
@login_required
@admin_required
def payme_card_bind():
    company = _current_company()
    if company is None:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("payment_page"))

    if not payme_subscribe.is_configured():
        flash(lang_module.translate("payment.not_configured_flash", g.lang), "error")
        return redirect(url_for("payment_page"))

    pan = re.sub(r"\D", "", request.form.get("card_number", ""))
    expire = re.sub(r"\D", "", request.form.get("card_expire", ""))
    if len(pan) < 16 or len(expire) != 4:
        flash(lang_module.translate("payment.bad_card_flash", g.lang), "error")
        return redirect(url_for("payment_page"))

    try:
        card = payme_subscribe.create_card(pan, expire)
    except payme_subscribe.PaymeSubscribeError as e:
        flash(lang_module.translate("payment.bind_error_flash", g.lang, error=e), "error")
        return redirect(url_for("payment_page"))

    session = get_session()
    try:
        c = session.get(Company, company.id)
        if card["verify_needed"]:
            c.set_payme_card_pending_token(card["token"])
            session.commit()
            try:
                payme_subscribe.get_verify_code(card["token"])
            except payme_subscribe.PaymeSubscribeError as e:
                c.set_payme_card_pending_token(None)
                session.commit()
                flash(lang_module.translate("payment.sms_send_error_flash", g.lang, error=e), "error")
                return redirect(url_for("payment_page"))
            flash(lang_module.translate("payment.sms_sent_flash", g.lang), "success")
        else:
            c.set_payme_card_token(card["token"])
            c.payme_card_masked = card["masked"]
            c.set_payme_card_pending_token(None)
            session.commit()
            flash(lang_module.translate("payment.card_bound_flash", g.lang), "success")
    finally:
        session.close()
    return redirect(url_for("payment_page"))


@app.route("/tolov/karta/tasdiqlash", methods=["POST"])
@login_required
@admin_required
def payme_card_verify():
    company = _current_company()
    if company is None:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("payment_page"))

    code = request.form.get("code", "").strip()
    session = get_session()
    try:
        c = session.get(Company, company.id)
        pending_token = c.get_payme_card_pending_token()
        if not pending_token:
            flash(lang_module.translate("payment.no_pending_card_flash", g.lang), "error")
            return redirect(url_for("payment_page"))
        if not code:
            flash(lang_module.translate("payment.enter_sms_code_flash", g.lang), "error")
            return redirect(url_for("payment_page"))

        try:
            verified = payme_subscribe.verify_card(pending_token, code)
        except payme_subscribe.PaymeSubscribeError as e:
            flash(lang_module.translate("payment.verify_error_flash", g.lang, error=e), "error")
            return redirect(url_for("payment_page"))

        c.set_payme_card_token(verified["token"])
        c.payme_card_masked = verified["masked"]
        c.set_payme_card_pending_token(None)
        session.commit()
        flash(lang_module.translate("payment.card_verified_flash", g.lang), "success")
    finally:
        session.close()
    return redirect(url_for("payment_page"))


@app.route("/tolov/karta/ochirish", methods=["POST"])
@login_required
@admin_required
def payme_card_remove():
    company = _current_company()
    if company is None:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("payment_page"))

    session = get_session()
    try:
        c = session.get(Company, company.id)
        token = c.get_payme_card_token()
        if token:
            try:
                payme_subscribe.remove_card(token)
            except payme_subscribe.PaymeSubscribeError:
                logger.exception("Payme kartani o'chirishda xatolik (best-effort, company_id=%s)", company.id)
        c.set_payme_card_token(None)
        c.payme_card_masked = None
        c.set_payme_card_pending_token(None)
        session.commit()
        flash(lang_module.translate("payment.card_removed_flash", g.lang), "success")
    finally:
        session.close()
    return redirect(url_for("payment_page"))


@app.route("/tolov/avtotolov", methods=["POST"])
@login_required
@admin_required
def payme_autopay_toggle():
    company = _current_company()
    if company is None:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("payment_page"))

    enabled = request.form.get("enabled") == "1"
    session = get_session()
    try:
        c = session.get(Company, company.id)
        c.payme_autopay_enabled = enabled
        session.commit()
        flash(
            lang_module.translate("payment.autopay_on_flash", g.lang) if enabled
            else lang_module.translate("payment.autopay_off_flash", g.lang),
            "success",
        )
    finally:
        session.close()
    return redirect(url_for("payment_page"))


# ---------------------------------------------------------------------------
# Obuna/to'lov tekshiruvi -- 2026-08, foydalanuvchi so'rovi: "hammasini
# akkauntlani tarif asosida ishlidigan qilib ber tolovsiz ishlamasin".
#
# MUHIM: bu FAQAT web-kirishni (login qilingan sahifalar) to'xtatadi.
# Telegram bot buyruqlari va fon vazifalari (scheduler.py) hali BUTUN
# hisob uchun umumiy (ENV o'zgaruvchilar orqali) ishlaydi -- bularni ham
# kompaniya bo'yicha to'xtatish item 5'ning KEYINGI bosqichi (meta_api.py
# refaktori bilan bir vaqtda, `Company.meta_access_token`ga o'tilganda)
# amalga oshiriladi. Hozircha yagona kompaniya (Company #1, sizning o'z
# biznesingiz) `paid_until=NULL` (muddat cheklovisiz) bo'lgani uchun bu
# tekshiruv HOZIRGI ishlashga HECH QANDAY ta'sir qilmaydi.
# ---------------------------------------------------------------------------
_SUBSCRIPTION_EXEMPT_ENDPOINTS = {
    "login", "logout", "subscription_expired", "static",
    # 2026-09, tariflar/signup tizimi: bular muddati tugagan (yoki hali
    # to'lanmagan) kompaniya admin'i uchun ham OCHIQ turishi kerak --
    # aks holda "sinov tugadi" holatiga tushgan mijoz hatto TO'LASH
    # sahifasiga ham kira olmay qolardi.
    "signup", "pricing", "payment_page", "connect_accounts", "guide_page",
    # 2026-09, Payme Subscribe (avtomatik oylik to'lov): karta bog'lash/
    # tasdiqlash/o'chirish -- xuddi `payment_page` kabi, muddati tugagan
    # kompaniya ham AYNAN shu orqali to'lovni tiklashi kerak, shuning uchun
    # bular ham ochiq turishi SHART (aks holda "obuna tugadi" holatidagi
    # mijoz karta ham bog'lay olmay, cheksiz tsiklga tushib qolardi).
    "payme_card_bind", "payme_card_verify", "payme_card_remove", "payme_autopay_toggle",
    # Telegram server-server webhook -- login_required'siz, o'z ichki
    # tekshiruvi (CRON_SECRET yo'q, lekin Telegram tomonidan kelgan update)
    # bilan ishlaydi -- bu web-sessiya orqali kirilmaydigan endpoint.
    "webhook",
    # `/api/health` -- Render/monitoring uchun umumiy holat tekshiruvi.
    "health",
    # `/api/trigger/<job_name>` -- o'z CRON_SECRET tekshiruvi bilan
    # himoyalangan (login_required emas), qo'lda/monitoring uchun fallback.
    "manual_trigger",
    # MUHIM: `api_assistant` ATAYLAB bu ro'yxatda YO'Q -- bu login qilingan
    # foydalanuvchining AI-yordamchisi (OpenAI xarajati bor), obuna
    # tugagach BOSHQA hamma narsa kabi to'xtatilishi kerak.
}


def _endpoint_is_exempt(endpoint: str | None) -> bool:
    return not endpoint or endpoint in _SUBSCRIPTION_EXEMPT_ENDPOINTS


@app.before_request
def _enforce_subscription():
    if not current_user.is_authenticated:
        return None
    if _endpoint_is_exempt(request.endpoint):
        return None
    company_id = getattr(current_user, "company_id", None)
    if company_id is None:
        # Eski/noma'lum holat (masalan hali migratsiya to'liq o'tmagan) --
        # xavfsiz tomonga: TO'XTATMAYDI (kirishni rad etish o'rniga o'tkazib
        # yuboradi), chunki bu ATAYLAB qo'shilgan yangi tekshiruv -- hech
        # qachon aniqlanmagan sabab bilan mavjud mijozni saytdan chiqarib
        # tashlamasligi kerak.
        return None
    session = get_session()
    try:
        company = session.get(Company, company_id)
        if company is not None and not company.is_paid_up():
            return redirect(url_for("subscription_expired"))
    finally:
        session.close()
    return None


@app.route("/obuna-tugagan")
@login_required
def subscription_expired():
    return render_template("subscription_expired.html")


# ---------------------------------------------------------------------------
# Dashboard -- kompaniya bo'yicha UMUMIY KO'RINISH (lidlar holati, shu oy
# sotuv/oborot, menejerlar reytingi, qo'ng'iroq faolligi). Meta target/
# xarajat statistikasi endi ALOHIDA "/target" sahifasida (`target_page`).
# ---------------------------------------------------------------------------

@app.route("/")
def dashboard():
    # 2026-09, foydalanuvchi so'rovi ("надо сделать page для входа...
    # деталь всё объяснение, продажной"): ilgari `/` ATAYLAB `login_required`
    # bo'lgani uchun kirmagan mehmon darhol `/login`ga uloqtirilar edi --
    # mahsulot haqida hech narsa bilmagan odam login formasidan boshqa
    # hech narsa ko'rmasdi. Endi shu manzilning o'zi -- mehmon uchun ochiq
    # marketing/landing sahifa, login qilgan foydalanuvchi uchun esa hamon
    # xuddi avvalgidek dashboard. `login_required`/`module_required`
    # dekoratorlari OLIB TASHLANDI (ular funksiya TANASI ishga tushishidan
    # OLDIN qaytarib yuborar edi) -- ularning mantiqi pastda QO'LDA
    # takrorlangan, faqat "aks holda" shoxobchasida landing ko'rsatiladi.
    if not current_user.is_authenticated:
        return render_template("landing.html", plans=plans.localized_plan_list(plans.PLAN_LIST, g.lang), feature_matrix=plans.feature_matrix_for_lang(g.lang))
    if not permissions.has_module(current_user, "dashboard"):
        flash(lang_module.translate("common.no_module_access_flash", g.lang), "error")
        return redirect(url_for("leads_list") if "leads" in getattr(current_user, "allowed_modules", []) else url_for("logout"))
    company = _current_company()
    if company is not None and "dashboard" not in plans.modules_for_plan(company.plan):
        flash(
            lang_module.translate(
                "common.not_in_plan_flash_short", g.lang,
                plan_name=plans.localized_plan(plans.get_plan(company.plan), g.lang).name,
            ),
            "error",
        )
        return redirect(url_for("pricing"))

    period = request.args.get("period", "this_month")
    date_from = (request.args.get("date_from") or "").strip() or None
    date_to = (request.args.get("date_to") or "").strip() or None
    session = get_session()
    try:
        overview = _build_dashboard_overview(session, period=period, date_from=date_from, date_to=date_to)
    finally:
        session.close()
    return render_template("dashboard.html", o=overview)


# ---------------------------------------------------------------------------
# Bosh sahifa (landing) "Biz bilan bog'laning" formasi -- 2026-09, foydalanuvchi
# so'rovi ("web ozida ushatta pasida forma qilib qoy malumotlarini qabul
# qilish uchun ... formani tgda manga habar kesin"): potentsial mijoz
# ro'yxatdan o'tishdan oldin savol/murojaat qoldirishi mumkin bo'lgan oddiy
# forma. `Lead` modeli (CRM'dagi mijoz-lidlari) BILAN ALOQASI YO'Q -- bu
# butunlay boshqa narsa: Replix'ning O'ZINI sotib olish/bilish istagan
# odamning murojaati.
#
# Yetkazish ikki bosqichli, hech qachon yo'qolmasin uchun:
#   1. HAR DOIM `kv_store`ga (Postgres) yoziladi -- Telegram vaqtincha
#      ishlamay qolsa ham murojaat butunlay yo'qolmaydi.
#   2. Sozlangan bo'lsa (`LANDING_CONTACT_TELEGRAM_CHAT_ID` ENV) -- darhol
#      Telegram orqali ham yuboriladi. Sozlanmagan/xato bo'lsa -- jim
#      o'tkaziladi (forma foydalanuvchiga HAR DOIM "qabul qilindi" deydi,
#      chunki 1-qadam allaqachon bajarilgan).
# ---------------------------------------------------------------------------
LANDING_CONTACT_TELEGRAM_CHAT_ID = os.environ.get("LANDING_CONTACT_TELEGRAM_CHAT_ID", "")


@app.route("/aloqa", methods=["POST"])
def landing_contact_submit():
    name = request.form.get("name", "").strip()
    phone = request.form.get("phone", "").strip()
    message = request.form.get("message", "").strip()

    if not name or not phone:
        flash("Ism va telefon raqamingizni kiriting.", "error")
        return redirect(url_for("dashboard") + "#aloqa")

    entry = {
        "name": name[:200], "phone": phone[:64], "message": message[:2000],
        "created_at": dt.datetime.utcnow().isoformat(),
        "lang": getattr(g, "lang", lang_module.DEFAULT_LANG),
    }
    try:
        submissions = kv_store.get_json("landing_contact_submissions", default=[])
        if not isinstance(submissions, list):
            submissions = []
        submissions.append(entry)
        kv_store.set_json("landing_contact_submissions", submissions[-200:])
    except Exception:
        logger.exception("Landing 'Biz bilan bog'laning' murojaatini kv_store'ga yozishda xatolik")

    # 2026-09, foydalanuvchi so'rovi ("kimdur toldirsa uni manga habar
    # bersin admin akkga"): ILGARI faqat alohida `LANDING_CONTACT_
    # TELEGRAM_CHAT_ID` ENV sozlangandagina xabar borardi -- u hech qachon
    # Render'da sozlanmagan edi, shuning uchun bu xabarnoma AMALDA HECH
    # QACHON ishlamagan. Endi ENV bo'lmasa ham, platforma egasining
    # standart xabar nishonlariga (`_daily_report_targets()` -- kunlik
    # hisobot/CPL ogohlantirishi ketadigan O'SHA guruh(lar)) DARHOL boradi
    # -- qo'shimcha sozlash SHART emas.
    try:
        targets = [int(LANDING_CONTACT_TELEGRAM_CHAT_ID)] if LANDING_CONTACT_TELEGRAM_CHAT_ID else _daily_report_targets()
        text = (
            "\U0001F4E9 Yangi murojaat (replix.uz)\n"
            f"Ism: {name}\nTelefon: {phone}\n"
            + (f"Xabar: {message}\n" if message else "")
        )
        for chat_id in targets:
            tg_send(chat_id, text)
    except Exception:
        logger.exception("Landing murojaatini Telegram'ga yuborishda xatolik")

    flash("Rahmat! Murojaatingiz qabul qilindi -- tez orada bog'lanamiz.", "success")
    return redirect(url_for("dashboard") + "#aloqa")


# 2026-09, foydalanuvchi so'rovi ("hamma joyda sana tanlashni Lead
# Analytics'dagi kalendarga o'xshatib qil"): Dashboard/Target/Individual
# tekshirish sahifalarining barchasi ENDI shu BITTA umumiy preset->nom
# lug'atidan foydalanadi (ilgari faqat Dashboard'da `_DASHBOARD_PERIOD_LABELS`
# bor edi, va u "Shu hafta"/"O'tgan hafta"/"Shu oy"/"O'tgan oy"/"Shu yil"
# kabi ko'p qiymatlarni UMUMAN o'z ichiga OLMAGANDI -- shu preset'larni
# tanlasa ham natija jimgina "Shu oy"ga qaytib ketardi, bu HAQIQIY XATO edi,
# shu bilan birga tuzatildi).
_PERIOD_PRESET_LABELS = {
    "today": "Bugun", "yesterday": "Kecha",
    "last_7d": "So'nggi 7 kun", "last_14d": "So'nggi 14 kun",
    "last_28d": "So'nggi 28 kun", "last_30d": "So'nggi 30 kun",
    "last_90d": "So'nggi 90 kun",
    "this_week_mon_today": "Shu hafta", "last_week_mon_sun": "O'tgan hafta",
    "this_month": "Shu oy", "last_month": "O'tgan oy", "this_year": "Shu yil",
    "maximum": "Maksimal",
}


def _fmt_period_date(d: str) -> str:
    """`YYYY-MM-DD` -> `DD.MM.YYYY` (o'qish qulay bo'lishi uchun, sana
    tanlagichlarning barchasida bir xil format)."""
    try:
        y, m, dd = d.split("-")
        return f"{dd}.{m}.{y}"
    except ValueError:
        return d


def _period_label(period: str, date_from: str | None, date_to: str | None) -> str:
    """Sana-tanlagich trigger tugmasida ko'rsatiladigan matn -- aniq oraliq
    tanlangan bo'lsa (`period == "custom"`) ikkala sanani ko'rsatadi, aks
    holda `_PERIOD_PRESET_LABELS`dan mos nomni qaytaradi."""
    if period == "custom" and date_from and date_to:
        return f"{_fmt_period_date(date_from)} — {_fmt_period_date(date_to)}"
    return _PERIOD_PRESET_LABELS.get(period, period)


def _dashboard_period_bounds(period: str, date_from: str | None, date_to: str | None, month_start, month_end):
    """Dashboard'ning tepadagi KPI kartochkalari ("Yangi lidlar"/"Sotuvlar"/
    "Oborot") qaysi sana oralig'i uchun hisoblanishini aniqlaydi.

    MUHIM (2026-08, foydalanuvchi so'rovi: "sana bo'yicha ko'rish ham qo'shish
    kerak, nechta lead tushdi bugun bilib olish uchun, sana oralig'ini ham
    ko'rish mumkin bo'lsin, Meta target'ga o'xshab"): ilgari Dashboard
    BUTUNLAY qattiq joriy taqvim oyiga bog'langan edi -- "bugun" yoki boshqa
    biror davrni alohida ko'rish imkoni yo'q edi. Endi Target sahifasidagi
    kabi tayyor davrlar ('today'/'last_7d'/'last_30d'/'last_90d') + 'custom'
    (Meta Ads Manager'dagi kabi aniq sanalar oralig'i) qo'llab-quvvatlanadi,
    standart esa avvalgidek 'this_month' (joriy oy)."""
    if period == "custom" and date_from and date_to:
        bounds = custom_range_bounds_utc(date_from, date_to)
        if bounds:
            return bounds[0], bounds[1], _period_label("custom", date_from, date_to)
    if period == "maximum":
        # "Maksimal" -- CRM tomonida filtr UMUMAN qo'yilmasin degani (butun
        # mavjud tarix), boshqa preset'lar kabi aniq [start, end) kerak
        # bo'lgani uchun juda uzoq o'tmishdan hozirgacha oraliq beriladi.
        return dt.datetime(2000, 1, 1), dt.datetime.utcnow() + dt.timedelta(days=1), _PERIOD_PRESET_LABELS["maximum"]
    if period in _PERIOD_PRESET_LABELS:
        bounds = _date_preset_bounds_utc(period)
        if bounds:
            return bounds[0], bounds[1], _PERIOD_PRESET_LABELS[period]
    return month_start, month_end, "Shu oy"


def _build_dashboard_overview(session, period: str = "this_month", date_from: str | None = None, date_to: str | None = None) -> dict:
    """Bosh sahifa ("Dashboard") uchun butun kompaniya bo'yicha umumiy
    ko'rinishni yig'adi -- lidlar holati (voronka taqsimoti), tanlangan davr
    bo'yicha yangi lid/sotuv/oborot, shu oydagi kunlik sotuv taqsimoti,
    menejerlar reytingi (KPI/bonus, har doim JORIY OYGA bog'liq -- KPI/bonus
    rejalari oylik bo'lgani uchun) va qo'ng'iroq faolligi (Moi Zvonki
    ulangan bo'lsa). `dashboard.html` shundan Chart.js diagrammalarini
    quradi."""
    now = dt.datetime.utcnow()
    year, month = now.year, now.month
    month_start, month_end = kpi_bonus.month_bounds(year, month)
    period_start, period_end, period_label = _dashboard_period_bounds(period, date_from, date_to, month_start, month_end)

    # 1) Lidlar holati -- voronka bosqichlari bo'yicha taqsimot
    stages = _active_funnel_stages(session)
    color_hex = {"blue": "#0B63F5", "good": "#059669", "bad": "#DC2626", "warn": "#D97706", "dim": "#94A3B8"}
    all_leads = session.query(Lead.id, Lead.status, Lead.created_at).all()
    total_leads = len(all_leads)
    leads_in_period = sum(1 for l in all_leads if l.created_at and period_start <= l.created_at < period_end)
    status_raw_counts: dict[str, int] = defaultdict(int)
    for l in all_leads:
        status_raw_counts[l.status] += 1
    status_breakdown = [
        {
            "key": s.key, "label": s.label, "count": status_raw_counts.get(s.key, 0),
            "color": color_hex.get(s.color, "#94A3B8"),
        }
        for s in stages
    ]

    sold_key = _sold_stage_key(stages)
    sold_total = status_raw_counts.get(sold_key, 0) if sold_key else 0
    conversion_pct = round((sold_total / total_leads) * 100, 1) if total_leads else 0.0

    # 2) Shu oydagi sotuvlar -- barcha menejerlar, kunlik taqsimot (diagramma
    # HAR DOIM joriy oy uchun, tanlangan davrdan qat'i nazar -- KPI/bonus
    # va "Sotuvlar dinamikasi" grafigi oylik tushunchaga bog'liq).
    def _sales_in_range(start, end):
        return (
            session.query(Sale)
            .filter(
                Sale.is_returned == False,  # noqa: E712
                Sale.amount >= kpi_bonus.get_min_sale_amount(company_id=current_user.company_id),
                Sale.sold_at >= start, Sale.sold_at < end,
            )
            .all()
        )

    sales_this_month = _sales_in_range(month_start, month_end)

    # Tepadagi KPI kartochkalari ("Sotuvlar"/"Oborot") uchun -- TANLANGAN
    # davr bo'yicha. Standart holatda (period="this_month") bu xuddi
    # yuqoridagi bilan bir xil oraliq, shuning uchun qayta so'ramaymiz.
    if period_start == month_start and period_end == month_end:
        sales_in_period = sales_this_month
    else:
        sales_in_period = _sales_in_range(period_start, period_end)
    sales_count_period = len(sales_in_period)
    turnover_period = sum(s.amount for s in sales_in_period)

    daily_turnover: dict[str, float] = defaultdict(float)
    for s in sales_this_month:
        if s.sold_at:
            daily_turnover[s.sold_at.strftime("%Y-%m-%d")] += s.amount
    today_key = now.strftime("%Y-%m-%d")
    sales_trend = []
    cur = month_start
    while cur < month_end:
        key = cur.strftime("%Y-%m-%d")
        if key > today_key:
            break
        sales_trend.append({"date": key, "day_label": cur.strftime("%d.%m"), "turnover": daily_turnover.get(key, 0.0)})
        cur += dt.timedelta(days=1)

    # 3) Menejerlar reytingi -- shu oy KPI/bonus
    managers_all = session.query(Manager).filter_by(role="manager", is_active=True).all()
    leaderboard = []
    total_bonus_month = 0.0
    for m in managers_all:
        r = _build_manager_kpi_report(session, m, year, month)
        bonus_total = r["bonus_a"] + r["bonus_b"] + r["bonus_c"]
        total_bonus_month += bonus_total
        leaderboard.append({
            "manager_id": r["manager_id"], "manager_name": r["manager_name"], "sales_count": r["sales_count"],
            "turnover": r["turnover"], "bonus_total": bonus_total, "jami": r["jami"],
            "sales_to_next_tier": r["sales_to_next_tier"],
            "next_progressive_tier": r["next_progressive_tier"],
            "projected_total_at_next_sales_tier": r["projected_total_at_next_sales_tier"],
            "turnover_to_next_milestone": r["turnover_to_next_milestone"],
            "next_turnover_milestone_amount": r["next_turnover_milestone_amount"],
            "projected_total_at_next_turnover_milestone": r["projected_total_at_next_turnover_milestone"],
        })
    leaderboard.sort(key=lambda x: x["turnover"], reverse=True)
    max_leaderboard_turnover = max((l["turnover"] for l in leaderboard), default=0) or 1

    # 4) Qo'ng'iroq faolligi -- shu oy, butun jamoa (Moi Zvonki ulangan bo'lsa)
    calls_overview = call_analytics.build_team_daily_call_counts(
        session, month_start, dt.datetime.strptime(today_key, "%Y-%m-%d") + dt.timedelta(days=1),
        norm_per_manager=kpi_bonus.get_kpi_config(current_user.company_id)["daily_calls_norm"],
    )

    # 5) Qayta aloqa (follow-up) -- bugun va muddati o'tgan, ENG YAQINLARI
    # tepada -- Dashboard'da darhol ko'rinishi uchun ("agent o'zi eslatib
    # tursin" talabi shu kartochka + navbar belgisi orqali qoplanadi).
    today_end = now.replace(hour=23, minute=59, second=59, microsecond=0)
    due_followups = (
        session.query(Lead)
        .filter(Lead.next_contact_at.isnot(None), Lead.next_contact_at <= today_end)
        .order_by(Lead.next_contact_at.asc())
        .all()
    )
    followups_overdue = sum(1 for l in due_followups if l.next_contact_at.date() < now.date())
    followups_today = sum(1 for l in due_followups if l.next_contact_at.date() == now.date())
    followups_preview = [{
        "id": l.id, "full_name": l.full_name or "Noma'lum", "phone": l.phone,
        "assigned_manager": l.assigned_manager.full_name if l.assigned_manager else "—",
        "next_contact_at": l.next_contact_at,
        "is_overdue": l.next_contact_at.date() < now.date(),
    } for l in due_followups[:6]]

    # 6) Target (Meta reklama) / SMM / Instagram DM -- QISQACHA ko'rinish
    # (2026-08, foydalanuvchi so'rovi: "dashboardga ham hamma malumotlani
    # qoshib qoygin, hamma narsani qosh, toliq malumotlar bolsin" --
    # ilgari bularni ko'rish uchun alohida /target, /smm, /instagram-
    # xabarlar sahifalariga o'tish kerak edi, Dashboard'da hech narsa
    # ko'rinmasdi). Uchalasi ham xuddi o'sha sahifalar kabi "target"
    # modul huquqiga bog'liq -- shu huquq yo'q foydalanuvchiga bu
    # bo'limlar umuman ko'rsatilmaydi (na so'rov yuboriladi, na panel
    # chiqadi), xatoga chidamli: Meta API vaqtincha ishlamay qolsa ham
    # butun Dashboard "Internal Server Error" bo'lib qolmasligi kerak.
    #
    # 2026-09 QO'SHILDI (foydalanuvchi shikoyati: "targetni kerak kerakmas
    # ochirib qoyvoti ... ochirsayam manga habar bersin"): CPL hard-kill
    # avtomatik pauza jurnali (`AdAutoActionLog`) ham shu yerda -- ILGARI
    # bu hodisaning YAGONA izi Telegram xabari edi (guruh sozlanmagan
    # bo'lsa BUTUNLAY ko'rinmas edi). Endi Dashboard so'nggi 7 kunlik
    # avtomatik pauzalarni Telegram sozlangan-sozlanmaganidan qat'i nazar
    # HAR DOIM ko'rsatadi. `AdAutoActionLog` `_COMPANY_SCOPED_MODELS`da
    # bo'lgani uchun so'rov AVTOMATIK faqat joriy kompaniyaning
    # yozuvlarini qaytaradi (boshqa kompaniyaning pauza tarixi sizib
    # chiqmaydi).
    target_summary = None
    target_not_connected = False
    smm_summary = None
    dm_summary = None
    auto_pause_events = []
    if permissions.has_module(current_user, "target"):
        try:
            auto_pause_cutoff = now - dt.timedelta(days=7)
            auto_pause_rows = (
                session.query(AdAutoActionLog)
                .filter(AdAutoActionLog.created_at >= auto_pause_cutoff)
                .order_by(AdAutoActionLog.created_at.desc())
                .limit(20)
                .all()
            )
            # Eng yangisi birinchi -- shu reklama keyin qayta yoqilgan bo'lsa
            # ("resumed"), eski "paused" yozuvida tugma ko'rsatilmaydi.
            resumed_after = set()
            auto_pause_events = []
            for r in auto_pause_rows:
                if r.action == "resumed":
                    resumed_after.add(r.ad_id)
                auto_pause_events.append({
                    "ad_id": r.ad_id, "action": r.action or "paused",
                    "ad_name": r.ad_name or r.ad_id, "reason": r.reason,
                    "cpl": r.cpl, "spend": r.spend, "created_at": r.created_at,
                    "can_resume": (r.action or "paused") == "paused" and r.ad_id not in resumed_after
                                  and current_user.role == "admin",
                })
        except Exception:
            logger.exception("Dashboard: CPL avtomatik pauza jurnalini olishda xato")

        meta_token, meta_account = _company_meta_creds(_current_company())
        if not (meta_token and meta_account):
            # 2026-09 -- "targeting ma'lumotlari boshqa loyihadan chiqib
            # qolyapti" tuzatildi: hali O'Z Meta hisobini ulamagan
            # kompaniyaga BOSHQA birovning (yoki sizning) ma'lumotini
            # HECH QACHON ko'rsatmaymiz -- shunchaki "ulanmagan" belgisi.
            target_not_connected = True
        else:
            try:
                target_data = get_kpis(level="campaign", date_preset="last_30d", active_only=True, access_token=meta_token, ad_account_id=meta_account)
                if not target_data.get("error"):
                    t = target_data["totals"]
                    target_summary = {
                        "spend": t.get("spend", 0.0),
                        "meta_leads": t.get("meta_leads", 0),
                        "crm_leads_total": t.get("crm_leads_total", 0),
                        "cpl": t.get("cpl", 0.0),
                        "sold": t.get("sold", 0),
                        "roi_percent": t.get("roi_percent", 0.0),
                        "active_campaigns": len(target_data.get("rows", [])),
                    }
            except Exception:
                logger.exception("Dashboard: Target qisqacha ma'lumotini olishda xato")

        try:
            smm_report_data = smm_analytics.build_smm_report(session, days=30)
            smm_summary = smm_report_data["platforms"]
        except Exception:
            logger.exception("Dashboard: SMM qisqacha ma'lumotini olishda xato")

        try:
            dm_report_data = ig_dm_analytics.build_dm_report(session, limit=200)
            dm_summary = dm_report_data["stats"]
        except Exception:
            logger.exception("Dashboard: Instagram DM qisqacha ma'lumotini olishda xato")

    return {
        "generated_at": now.isoformat(),
        "total_leads": total_leads,
        "leads_in_period": leads_in_period,
        "period": period,
        "period_label": period_label,
        "date_from": date_from,
        "date_to": date_to,
        "status_breakdown": status_breakdown,
        "sold_total": sold_total,
        "conversion_pct": conversion_pct,
        "sales_count_period": sales_count_period,
        "turnover_period": turnover_period,
        "sales_trend": sales_trend,
        "leaderboard": leaderboard,
        "max_leaderboard_turnover": max_leaderboard_turnover,
        "total_bonus_month": round(total_bonus_month),
        "calls_overview": calls_overview,
        "followups_overdue": followups_overdue,
        "followups_today": followups_today,
        "followups_preview": followups_preview,
        "auto_pause_events": auto_pause_events,
        "target_summary": target_summary,
        "target_not_connected": target_not_connected,
        "smm_summary": smm_summary,
        "dm_summary": dm_summary,
    }


# ---------------------------------------------------------------------------
# Target -- Meta reklama target/xarajat statistikasi (Campaigns/Ad sets/Ads
# jadvali). Ilgari shu sahifa "/" (Dashboard) edi -- endi alohida, chunki
# "Dashboard" endi butun kompaniya bo'yicha umumiy ko'rinish bo'ldi.
# ---------------------------------------------------------------------------

@app.route("/target")
@login_required
@module_required("target")
def target_page():
    period = request.args.get("period", "last_30d")
    level = request.args.get("level", "campaign")
    if level not in ("campaign", "adset", "ad"):
        level = "campaign"
    show_all = request.args.get("show_all") == "1"

    # 2026-09, foydalanuvchi so'rovi ("hamma joyda sana tanlashni Lead
    # Analytics'dagi kalendarga o'xshatib qil"): endi tayyor preset'lardan
    # TASHQARI aniq (ixtiyoriy) sana oralig'i ham qo'llab-quvvatlanadi --
    # `dashboard_data.get_kpis()` bunga allaqachon tayyor (Lead Analytics
    # uchun qo'shilgan `date_from`/`date_to`).
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()
    if period != "custom" or not (date_from and date_to):
        date_from = date_to = None

    meta_token, meta_account = _company_meta_creds(_current_company())
    if not (meta_token and meta_account):
        # 2026-09, foydalanuvchi shikoyati ("targeting ma'lumotlari boshqa
        # loyihadan chiqib qolyapti") tuzatildi: O'Z Meta hisobi hali
        # ulanmagan kompaniyaga BOSHQA hisobning ma'lumotini ko'rsatish
        # o'rniga aniq "ulanmagan" holatini qaytaramiz.
        data = {"not_connected": True, "rows": [], "totals": {}, "goal_breakdown": [], "generated_at": dt.datetime.utcnow().isoformat(), "level": level}
    else:
        try:
            data = get_kpis(level=level, date_preset=period, date_from=date_from, date_to=date_to, active_only=not show_all, access_token=meta_token, ad_account_id=meta_account)
        except Exception as e:
            # XAVFSIZLIK TUZATISHI (2026-09, to'liq sayt auditida topilgan):
            # bu yerda ILGARI `str(e)` to'g'ridan-to'g'ri foydalanuvchiga
            # (target.html'dagi qizil xato banneriga) chiqarilardi.
            # Tarmoq/proxy xatosi (masalan `requests.exceptions.ProxyError`)
            # yuz berganda, uning matni SO'RALGAN TO'LIQ URL'ni -- jumladan
            # `access_token=...` parametrini OCHIQ HOLDA -- o'z ichiga
            # oladi edi. To'liq texnik tafsilot pastda baribir logga
            # yoziladi (diagnostika uchun), lekin ekranga faqat xavfsiz,
            # umumiy xabar chiqariladi.
            logger.exception("Target: Meta ma'lumotlarini olishda xato")
            data = {"error": meta_api.safe_error_message(e), "rows": [], "totals": {}, "goal_breakdown": [], "generated_at": dt.datetime.utcnow().isoformat(), "level": level}
    period_label = _period_label(period, date_from, date_to)
    return render_template(
        "target.html", data=data, period=period, level=level, show_all=show_all,
        date_from=date_from or "", date_to=date_to or "", period_label=period_label,
    )


# ---------------------------------------------------------------------------
# Lead Analytics -- 2026-09, foydalanuvchi so'rovi: Target sahifasidagi
# kampaniya/adset/ad jadvaliga o'xshaydi, lekin uchta qo'shimcha ustun bilan
# (ACT/bog'lanildi, CONV.RATE, DEAL TIME -- qarang lead_analytics.py) va
# aniq kalendar-sana oralig'i tanlash bilan (referens: boshqa CRM
# tizimlarining "Lead Analytics" bo'limi, foydalanuvchi skrinshot bilan
# yubordi). To'rtinchi "CRM" tab'i kampaniya bo'yicha JAMLANMAGAN, xom
# lead ro'yxatini (shu davr uchun) ko'rsatadi.
# ---------------------------------------------------------------------------

@app.route("/lead-analytics")
@login_required
@module_required("lead_analytics")
def lead_analytics_page():
    period = request.args.get("period", "last_30d")
    level = request.args.get("level", "campaign")
    if level not in ("campaign", "adset", "ad", "crm"):
        level = "campaign"
    # 2026-09, foydalanuvchi so'rovi ("ro'yxasini yoqilgan/o'chirilgan qilib
    # ko'rsatish -- Target sahifasidagi kabi"): `get_lead_analytics()` bu
    # parametrni ALLAQACHON qabul qilardi (`active_only`), lekin bu route
    # uni hech qachon uzatmasdi -- shuning uchun Target'dagi "Faqat
    # yoqilganlarni ko'rsatish / Hammasini ko'rsatish" tugmasining ekvivalenti
    # Lead Analytics'da yo'q edi. Endi bir xil `show_all` query-parametri.
    show_all = request.args.get("show_all") == "1"
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()
    # Faqat "custom" davr ANIQ ikkala sana bilan birga kelganda ishlatiladi --
    # aks holda (masalan foydalanuvchi tezkor tanlovga qaytsa) eskirgan
    # sanalar tasodifan qolib ketmasligi uchun tozalanadi.
    if period != "custom" or not (date_from and date_to):
        date_from = date_to = None

    meta_token, meta_account = _company_meta_creds(_current_company())
    # "CRM" tab jadval darajasiga ega emas (xom lead ro'yxati) -- lekin
    # tepadagi KPI pliltkalar/"Won dynamics" grafigi baribir kampaniya
    # darajasidagi hisobga tayanadi.
    table_level = "campaign" if level == "crm" else level
    if not (meta_token and meta_account):
        data = {
            "not_connected": True, "rows": [], "totals": {}, "goal_breakdown": [],
            "won_dynamics": [], "pipeline_totals": {},
            "generated_at": dt.datetime.utcnow().isoformat(), "level": table_level,
        }
    else:
        try:
            data = lead_analytics.get_lead_analytics(
                level=table_level, date_preset=period, date_from=date_from, date_to=date_to,
                active_only=not show_all, access_token=meta_token, ad_account_id=meta_account,
            )
        except Exception as e:
            # XAVFSIZLIK: target_page()dagi bilan bir xil qoida -- xom
            # exception matni emas, xavfsiz umumiy xabar ko'rsatiladi.
            logger.exception("Lead Analytics: ma'lumot olishda xato")
            data = {
                "error": meta_api.safe_error_message(e), "rows": [], "totals": {}, "goal_breakdown": [],
                "won_dynamics": [], "pipeline_totals": {},
                "generated_at": dt.datetime.utcnow().isoformat(), "level": table_level,
            }

    # 2026-09, foydalanuvchi so'rovi ("targetlarni tanlab CRM'ga o'tsa, o'sha
    # payt kelgan lidlar chiqishi kerak"): "CRM'ga o'tish" tugmasi tanlangan
    # target(lar) BILAN BIRGA joriy davrni ham `/leads`ga uzatishi kerak --
    # lekin `leads_list()` faqat ANIQ `date_from`/`date_to` (YYYY-MM-DD)
    # qabul qiladi, tayyor preset nomini emas. Shuning uchun preset bo'lsa
    # ham (masalan "last_30d"), uning haqiqiy sana chegaralari shu yerda
    # OLDINDAN hisoblab, mahalliy (Toshkent) YYYY-MM-DD satriga aylantirib
    # qo'yiladi -- `custom_range_bounds_utc()`ning teskarisi.
    date_bounds_for_crm = custom_range_bounds_utc(date_from, date_to) if (date_from and date_to) else _date_preset_bounds_utc(period)
    if date_bounds_for_crm:
        _b_start, _b_end = date_bounds_for_crm
        crm_link_date_from = tz_utils.to_local(_b_start).date().isoformat()
        crm_link_date_to = (tz_utils.to_local(_b_end) - dt.timedelta(days=1)).date().isoformat()
    else:
        crm_link_date_from = crm_link_date_to = ""

    crm_leads = []
    stage_color_by_key, stage_label_by_key = {}, {}
    if level == "crm" and not data.get("error") and not data.get("not_connected"):
        date_bounds = date_bounds_for_crm
        session = get_session()
        try:
            stages = _active_funnel_stages(session)
            stage_color_by_key = {s.key: s.color for s in stages}
            stage_label_by_key = {s.key: s.label for s in stages}
            q = session.query(Lead).order_by(Lead.created_at.desc())
            if date_bounds:
                start_utc, end_utc = date_bounds
                effective_created = func.coalesce(Lead.lead_created_time, Lead.created_at)
                q = q.filter(effective_created >= start_utc, effective_created < end_utc)
            crm_leads = [{
                "id": l.id, "full_name": l.full_name, "phone": l.phone,
                "campaign_name": l.campaign_name, "form_name": l.form_name, "source": l.source,
                "status": l.status, "created_at": l.created_at,
            } for l in q.limit(300).all()]
        finally:
            session.close()

    return render_template(
        "lead_analytics.html", data=data, period=period, level=level, show_all=show_all,
        date_from=date_from or "", date_to=date_to or "",
        crm_link_date_from=crm_link_date_from, crm_link_date_to=crm_link_date_to,
        crm_leads=crm_leads, stage_color_by_key=stage_color_by_key, stage_label_by_key=stage_label_by_key,
    )


# ---------------------------------------------------------------------------
# Analitika -- barcha hisobotlarni asta-sekin to'plab boradigan umumiy bo'lim
# (target/xarajat, menejerlar faolligi, qo'ng'iroq statistikasi).
# ---------------------------------------------------------------------------

@app.route("/analitika")
@login_required
@module_required("analytics")
def analytics_page():
    period = request.args.get("period", "last_30d")
    # MUHIM (2026-09, foydalanuvchi shikoyati bilan bir turdagi xato --
    # "targeting ma'lumotlari boshqa loyihadan chiqib qolyapti"): bu yer
    # HALI ham global/env Meta hisobidan foydalanardi, garchi target_page()
    # va dashboard allaqachon o'z-kompaniya hisobiga o'tkazilgan bo'lsa ham.
    # Endi shu yerda ham AYNAN o'sha qoidaga amal qilinadi -- kompaniyaning
    # O'Z Meta hisobi ulanmagan bo'lsa, boshqa hisobning ma'lumoti EMAS,
    # aniq "ulanmagan" holati ko'rsatiladi.
    meta_token, meta_account = _company_meta_creds(_current_company())
    if not (meta_token and meta_account):
        target_data = {"not_connected": True, "rows": [], "totals": {}, "goal_breakdown": [], "generated_at": dt.datetime.utcnow().isoformat(), "level": "campaign"}
    else:
        try:
            target_data = get_kpis(level="campaign", date_preset=period, active_only=True, access_token=meta_token, ad_account_id=meta_account)
        except Exception as e:
            logger.exception("Analitika: target ma'lumotlarini olishda xato")
            target_data = None

    session = get_session()
    try:
        since = dt.datetime.utcnow() - dt.timedelta(days=30)
        managers_all = session.query(Manager).filter_by(is_active=True).all()
        managers_by_id = {m.id: m for m in managers_all}

        # Menejerlar bo'yicha kunlik faollik -- LeadNote (izoh/holat o'zgarishi
        # yozilgan har safar "shu menejer shu kuni ish qildi" deb hisoblanadi).
        notes = session.query(LeadNote).filter(LeadNote.created_at >= since, LeadNote.manager_id.isnot(None)).all()
        daily_by_manager = {}
        for n in notes:
            mname = managers_by_id.get(n.manager_id)
            mname = (mname.full_name or mname.username) if mname else f"ID {n.manager_id}"
            day = n.created_at.strftime("%Y-%m-%d")
            daily_by_manager.setdefault(mname, {}).setdefault(day, 0)
            daily_by_manager[mname][day] += 1

        manager_activity = []
        for mname, by_day in daily_by_manager.items():
            total = sum(by_day.values())
            days_active = len(by_day)
            manager_activity.append({
                "manager_name": mname,
                "total_actions": total,
                "days_active": days_active,
                "avg_per_day": round(total / days_active, 1) if days_active else 0,
            })
        manager_activity.sort(key=lambda m: m["total_actions"], reverse=True)

        # Lidlar bo'yicha: necha nafari kuniga qanday kelgan / holat taqsimoti.
        leads_since = session.query(Lead).filter(Lead.created_at >= since).all()
        leads_by_day = {}
        for l in leads_since:
            day = (l.created_at or dt.datetime.utcnow()).strftime("%Y-%m-%d")
            leads_by_day[day] = leads_by_day.get(day, 0) + 1
        leads_daily = sorted(leads_by_day.items(), key=lambda kv: kv[0], reverse=True)[:14]

        status_counts = {}
        for l in leads_since:
            status_counts[l.status] = status_counts.get(l.status, 0) + 1

        # Qo'ng'iroq statistikasi (Moi Zvonki ulangan bo'lsa) -- ulanmagan
        # bo'lsa aniq "hali ulanmagan" holati ko'rsatiladi, "hech kim
        # gaplashmagan" deb noto'g'ri talqin qilinmasligi uchun.
        call_configured = call_sync.is_configured_for(_current_company())
        call_summary = None
        if call_configured:
            check = call_analytics.build_individual_check(session, since)
            call_summary = {
                "total_sessions": check["total_sessions"],
                "suspicious_count": check["suspicious_count"],
                "has_data": check["has_data"],
                "top_managers": check["manager_summary"][:5],
            }

        # --- KPI/bonus hisobot (oylik, kun/menejer bo'yicha tanlash) -- faqat
        # admin ko'radi, chunki bu maosh/bonus ma'lumoti. ---
        kpi_reports = None
        kpi_month_str = None
        kpi_selected_manager = request.args.get("kpi_manager", "all")
        sales_managers = []
        lead_sync_status = None
        lead_sync_setup = None
        if current_user.role == "admin":
            sales_managers = session.query(Manager).filter_by(role="manager", is_active=True).order_by(Manager.full_name).all()
            now = dt.datetime.utcnow()
            kpi_month_str = request.args.get("kpi_month") or now.strftime("%Y-%m")
            try:
                kpi_year, kpi_month_num = (int(x) for x in kpi_month_str.split("-"))
            except (ValueError, TypeError):
                kpi_year, kpi_month_num = now.year, now.month
                kpi_month_str = now.strftime("%Y-%m")

            target_managers = sales_managers
            if kpi_selected_manager != "all":
                target_managers = [m for m in sales_managers if str(m.id) == kpi_selected_manager]
            kpi_reports = [_build_manager_kpi_report(session, m, kpi_year, kpi_month_num) for m in target_managers]

            # 2026-09 multi-tenant: har bir kompaniyaning O'Z lead-sync
            # holati -- boshqa (masalan standart/global) kompaniyaning
            # holati bu yerda ko'rsatilmasligi kerak.
            _analytics_company = _current_company()
            lead_sync_status = lead_sync.get_last_status(_analytics_company.id if _analytics_company else None)
            # Lidlar umuman tortilmasligining eng ko'p sababi -- sahifa yoki
            # token ulanmagan (bunday kompaniya sync ro'yxatiga kirmaydi va
            # ilgari buni hech narsa ko'rsatmasdi).
            lead_sync_setup = {
                "page": bool(getattr(_analytics_company, "meta_page_id", None)),
                "token": bool(getattr(_analytics_company, "meta_access_token", None)),
                "active": bool(getattr(_analytics_company, "is_active", True)),
            }
    finally:
        session.close()

    return render_template(
        "analytics.html",
        period=period,
        target_data=target_data,
        manager_activity=manager_activity,
        leads_daily=leads_daily,
        status_counts=status_counts,
        total_leads_30d=len(leads_since),
        call_configured=call_configured,
        call_summary=call_summary,
        kpi_reports=kpi_reports,
        kpi_month=kpi_month_str,
        kpi_selected_manager=kpi_selected_manager,
        sales_managers=sales_managers,
        lead_sync_status=lead_sync_status,
        lead_sync_setup=lead_sync_setup,
    )


# ---------------------------------------------------------------------------
# CRM: lidlar
# ---------------------------------------------------------------------------

def _active_funnel_stages(session):
    """Faol voronka bosqichlarini tartib bo'yicha qaytaradi -- admin
    /settings/funnel'da qo'shgan/o'zgartirgan bosqichlar shu yerdan o'qiladi,
    filter tugmalari va status <select> shularga qarab quriladi."""
    return session.query(FunnelStage).filter_by(is_active=True).order_by(FunnelStage.sort_order).all()


def _build_manager_kpi_report(session, manager, year: int, month: int) -> dict:
    """Bitta menejer uchun bitta oylik KPI/bonus hisobotini yig'adi
    (`kpi_bonus.compute_manager_report()`ga uzatiladigan xom ma'lumotni
    bazadan o'qiydi -- minimal chek va vozvrat filtri shu yerda qo'llanadi)."""
    start, end = kpi_bonus.month_bounds(year, month)
    sales = (
        session.query(Sale)
        .filter(
            Sale.manager_id == manager.id,
            Sale.is_returned == False,  # noqa: E712
            Sale.amount >= kpi_bonus.get_min_sale_amount(company_id=current_user.company_id),
            Sale.sold_at >= start, Sale.sold_at < end,
        )
        .order_by(Sale.sold_at.asc())
        .all()
    )
    valid_sales = []
    for s in sales:
        days_since_first = None
        if s.sale_number == 2:
            first = session.query(Sale).filter_by(lead_id=s.lead_id, sale_number=1).first()
            if first and first.sold_at and s.sold_at:
                days_since_first = (s.sold_at - first.sold_at).total_seconds() / 86400.0
        valid_sales.append({
            "sale_number": s.sale_number, "amount": s.amount, "sold_at": s.sold_at,
            "days_since_first_sale": days_since_first, "lead_id": s.lead_id,
        })
    kpi_cfg = kpi_bonus.get_kpi_config(manager.company_id)
    report = kpi_bonus.compute_manager_report(valid_sales, year, month, manager.hire_date, cfg=kpi_cfg)
    report["manager_id"] = manager.id
    report["manager_name"] = manager.full_name or manager.username
    report["repeat_customers"] = _build_repeat_customer_breakdown(session, manager.id, valid_sales, kpi_cfg)
    report["daily_calls"] = call_analytics.build_daily_call_counts(
        session, manager.id, start, end, norm=kpi_cfg["daily_calls_norm"]
    )
    return report


def _build_repeat_customer_breakdown(session, manager_id: int, valid_sales: list, kpi_cfg: "dict | None" = None) -> dict:
    """"Qayta sotuv KPI (batafsil)" kartochkasi uchun -- shu oyda 15 kun
    ICHIDA 2-marta xarid qilgan (ya'ni "mijozni faollashtirish" bonusining
    2-xarid shartiga to'g'ri kelgan) har bir mijoz uchun 1- va 2-xarid
    qatorlarini, har birining Fixed/0.5%/Jami bonus tafsilotini yig'adi."""
    qualifying_lead_ids = {
        s["lead_id"] for s in valid_sales
        if s["sale_number"] == 2 and s.get("days_since_first_sale") is not None
        and s["days_since_first_sale"] <= (kpi_cfg or kpi_bonus.DEFAULT_KPI_CONFIG)["repeat_window_days"]
    }
    if not qualifying_lead_ids:
        return {"customers": [], "total": 0.0}

    leads_by_id = {
        l.id: l for l in session.query(Lead).filter(Lead.id.in_(qualifying_lead_ids)).all()
    }

    customers = []
    grand_total = 0.0
    for lead_id in qualifying_lead_ids:
        lead_sales = (
            session.query(Sale)
            .filter(
                Sale.lead_id == lead_id,
                Sale.manager_id == manager_id,
                Sale.is_returned == False,  # noqa: E712
                Sale.sale_number.in_([1, 2]),
            )
            .order_by(Sale.sale_number.asc())
            .all()
        )
        lead = leads_by_id.get(lead_id)
        rows = []
        customer_total = 0.0
        first_sold_at = None
        for s in lead_sales:
            if s.sale_number == 1:
                fixed, first_sold_at = float((kpi_cfg or kpi_bonus.DEFAULT_KPI_CONFIG)["activation_first_fixed"]), s.sold_at
            else:
                days_since_first = None
                if first_sold_at and s.sold_at:
                    days_since_first = (s.sold_at - first_sold_at).total_seconds() / 86400.0
                elif s.sale_number == 2:
                    first = next((x for x in lead_sales if x.sale_number == 1), None)
                    if first and first.sold_at and s.sold_at:
                        days_since_first = (s.sold_at - first.sold_at).total_seconds() / 86400.0
                if days_since_first is not None and days_since_first <= (kpi_cfg or kpi_bonus.DEFAULT_KPI_CONFIG)["repeat_window_days"]:
                    fixed = float((kpi_cfg or kpi_bonus.DEFAULT_KPI_CONFIG)["activation_second_fixed"])
                else:
                    fixed = 0.0
            pct = s.amount * (kpi_cfg or kpi_bonus.DEFAULT_KPI_CONFIG)["activation_percent"] / 100.0
            total = fixed + pct
            customer_total += total
            rows.append({
                "sale_number": s.sale_number, "amount": s.amount, "sold_at": s.sold_at,
                "fixed": fixed, "pct": pct, "total": total,
            })
        if not rows:
            continue
        grand_total += customer_total
        customers.append({
            "lead_id": lead_id,
            "lead_name": (lead.full_name if lead else None) or "Noma'lum",
            "phone": lead.phone if lead else None,
            "sales": rows,
            "customer_total": customer_total,
        })

    customers.sort(key=lambda c: c["sales"][0]["sold_at"] or dt.datetime.min)
    return {"customers": customers, "total": grand_total}


def _recompute_lead_sale_total(session, lead) -> None:
    """`Lead.sale_amount`/`sold_at`ni shu leadning barcha QAYTARILMAGAN
    `Sale` yozuvlaridan qayta hisoblaydi -- dashboard/eski kod bular orqali
    ishlashda davom etadi, haqiqiy tafsilot esa `Sale` jadvalida saqlanadi."""
    valid_sales = (
        session.query(Sale)
        .filter(Sale.lead_id == lead.id, Sale.is_returned == False)  # noqa: E712
        .order_by(Sale.sold_at.asc())
        .all()
    )
    if valid_sales:
        lead.sale_amount = sum(s.amount for s in valid_sales)
        lead.sold_at = valid_sales[0].sold_at
    else:
        lead.sale_amount = None
        lead.sold_at = None


def _sold_stage_key(stages) -> str | None:
    """Voronkadagi "sold" (sotildi) kategoriyasiga tegishli birinchi
    bosqich kalitini qaytaradi -- sotuv qo'shilganda lead statusi avtomatik
    shu bosqichga o'tkaziladi (agar hali sotilgan deb belgilanmagan bo'lsa)."""
    for s in stages:
        if s.category == "sold":
            return s.key
    return None


_LEAD_SOURCE_LABELS = {"meta": "Meta", "manual": "Qo'lda", "import": "Import", "dm": "Instagram DM"}
_LEADS_PER_PAGE = 50


@app.route("/leads")
@login_required
@module_required("leads")
def leads_list():
    status_filter = request.args.get("status", "")
    search_q = request.args.get("q", "").strip()
    # 2026-09, foydalanuvchi so'rovi ("forma bo'yicha, import bo'yicha, sana
    # bo'yicha, filtrlash to'liq mumkin bo'lsin"): qo'shimcha filtrlar --
    # forma (bir nechtasi tanlanishi mumkin, "Filtr" tugmasidagi
    # katakchalar), manba ("import" ham shu -- Lead.source ning uchta
    # qiymatidan biri), va sana oralig'i.
    form_ids = [f for f in request.args.getlist("form_id") if f]
    source_filters = [s for s in request.args.getlist("source") if s in _LEAD_SOURCE_LABELS]
    # 2026-09, foydalanuvchi so'rovi ("targetlarni tanlash mumkin bo'lsin va
    # CRM'ga o'tish tugmasi bo'lsin -- kompaniyalarni [targetlarni] tanlab,
    # CRM'ga o'tsa, o'sha lidlar chiqib kelsin"): Lead Analytics'dagi
    # "Kampaniyalar" jadvalidan bir yoki bir nechta target(campaign)
    # belgilab, "CRM'ga o'tish" bosilganda shu yerga keladi -- `form_id`
    # bilan bir xil andoza (ko'p qiymatli, checkbox-filtr).
    campaign_ids = [c for c in request.args.getlist("campaign_id") if c]
    adset_ids = [c for c in request.args.getlist("adset_id") if c]
    ad_ids = [c for c in request.args.getlist("ad_id") if c]
    # 2026-09, foydalanuvchi so'rovi ("CRM'da ham sanani tanlash kerak bo'lsin,
    # Lead Analytics'ga o'xshab"): endi shu yerda ham umumiy kalendar-sana
    # tanlagich (tezkor preset'lar + aniq oraliq) ishlaydi -- Target/Lead
    # Analytics'dagi bilan bir xil `period`/`date_from`/`date_to` andozasi.
    # Standart -- "maximum" (hammasi), CRM'ning avvalgi (filtrsiz) xatti-
    # harakatini saqlab qolish uchun. `period` berilmagan, lekin `date_from`/
    # `date_to` bergan bo'lsa (masalan Lead Analytics'dagi "CRM'ga o'tish"
    # tugmasi orqali kelgan eski-uslubdagi havola) -- "custom" deb qabul
    # qilinadi, orqaga moslik uchun.
    period = request.args.get("period", "").strip()
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()
    if not period:
        period = "custom" if (date_from and date_to) else "maximum"
    if period != "custom" or not (date_from and date_to):
        date_from = date_to = None
    # "yangi" (hali bog'lanilmagan) yoki "ishlangan" (bog'lanilgan/sifatli/
    # sifatsiz/sotilgan -- barchasi "yangi"dan boshqa) bo'yicha filtr --
    # `/companies`dagi "CRM ko'rish" modalidan keladi (2026-09, foydalanuvchi
    # so'rovi: "obrabotka qilinganlarni yoki obrabotka qilinmagan, yangi
    # bo'lsa ... tanlab berish kerak"). Aniq `status` berilgan bo'lsa, u
    # ustun turadi (pastda).
    status_group = request.args.get("status_group", "")  # "new" | "processed" | ""
    try:
        page = max(int(request.args.get("page", "1")), 1)
    except ValueError:
        page = 1

    # 2026-09, foydalanuvchi so'rovi ("kompaniyalarni tanlab, leadlarga
    # kirish mumkin bo'lsin"): platforma egasi `/companies`dagi "CRM
    # ko'rish" tugmasi orqali BOSHQA kompaniyaning lidlarini, hisobiga
    # kirib-chiqmasdan, to'g'ridan-to'g'ri shu sahifada ko'rishi mumkin --
    # `db.scoped_as()` orqali (`_managers_view`dagi bilan bir xil andoza).
    # Oddiy foydalanuvchi uchun bu parametr e'tiborga olinmaydi (faqat
    # o'zining kompaniyasini ko'radi, avvalgidek).
    viewing_company = None
    requested_company_id = request.args.get("company_id", type=int)
    scope_company_id = current_user.company_id
    if requested_company_id and _is_platform_owner():
        scope_company_id = requested_company_id

    session = get_session()
    try:
        with db.scoped_as(scope_company_id):
            if requested_company_id and _is_platform_owner():
                viewing_company = session.get(Company, scope_company_id)
            # 2026-09, tariflar qayta ko'rib chiqilganda qo'shildi (foydalanuvchi
            # so'rovi: "besh yuzta lidga jam qilamizmi... shunaqa qilish
            # kerak"): CRM'ning O'ZI (filtrsiz, butun kompaniya) qancha
            # lid ishlatganini shu yerda olamiz -- `plans.leads_usage_status()`
            # FAQAT ogohlantirish uchun, yangi lidlarni HECH QACHON
            # bloklamaydi (Meta'dan kelayotgan haqiqiy lid yo'qolmasligi
            # kerak).
            scope_company_row = viewing_company or session.get(Company, scope_company_id)
            leads_usage = plans.leads_usage_status(
                session.query(Lead).count(),
                plans.leads_limit_for_plan(scope_company_row.plan if scope_company_row else None),
            )
            stages = _active_funnel_stages(session)
            available_forms = (
                session.query(Lead.form_id, Lead.form_name, func.count(Lead.id))
                .filter(Lead.form_id.isnot(None))
                .group_by(Lead.form_id, Lead.form_name)
                .order_by(func.count(Lead.id).desc())
                .all()
            )
            available_campaigns = (
                session.query(Lead.campaign_id, Lead.campaign_name, func.count(Lead.id))
                .filter(Lead.campaign_id.isnot(None))
                .group_by(Lead.campaign_id, Lead.campaign_name)
                .order_by(func.count(Lead.id).desc())
                .all()
            )

            q = session.query(Lead).order_by(Lead.created_at.desc())
            if status_filter:
                q = q.filter(Lead.status == status_filter)
            elif status_group in ("new", "processed"):
                new_keys = lead_analytics._new_stage_keys(session)
                q = q.filter(Lead.status.in_(new_keys)) if status_group == "new" else q.filter(Lead.status.notin_(new_keys))
            if search_q:
                like = f"%{search_q}%"
                q = q.filter(
                    (Lead.full_name.ilike(like)) | (Lead.phone.ilike(like)) | (Lead.phone2.ilike(like))
                    | (Lead.campaign_name.ilike(like))
                )
            if form_ids:
                q = q.filter(Lead.form_id.in_(form_ids))
            if campaign_ids:
                q = q.filter(Lead.campaign_id.in_(campaign_ids))
            if adset_ids:
                q = q.filter(Lead.adset_id.in_(adset_ids))
            if ad_ids:
                q = q.filter(Lead.ad_id.in_(ad_ids))
            if source_filters:
                q = q.filter(Lead.source.in_(source_filters))
            if period == "maximum":
                date_bounds = None
            elif period == "custom" and date_from and date_to:
                date_bounds = custom_range_bounds_utc(date_from, date_to)
            elif period in _PERIOD_PRESET_LABELS:
                date_bounds = _date_preset_bounds_utc(period)
            else:
                date_bounds = None
            if date_bounds:
                start_utc, end_utc = date_bounds
                effective_created = func.coalesce(Lead.lead_created_time, Lead.created_at)
                q = q.filter(effective_created >= start_utc, effective_created < end_utc)

            total_count = q.count()
            total_pages = max((total_count + _LEADS_PER_PAGE - 1) // _LEADS_PER_PAGE, 1)
            page = min(page, total_pages)
            leads = q.offset((page - 1) * _LEADS_PER_PAGE).limit(_LEADS_PER_PAGE).all()
            rows = [{
                "id": l.id, "full_name": l.full_name, "phone": l.phone, "phone2": l.phone2,
                "campaign_name": l.campaign_name, "adset_name": l.adset_name, "ad_name": l.ad_name,
                "form_name": l.form_name,
                "status": l.status, "source": l.source,
                "created_at": l.created_at, "assigned_manager": l.assigned_manager.full_name if l.assigned_manager else None,
                "sale_amount": l.sale_amount,
            } for l in leads]
            stage_rows = [{"key": s.key, "label": s.label} for s in stages]
            stage_color_by_key = {s.key: s.color for s in stages}
            stage_label_by_key = {s.key: s.label for s in stages}
            form_options = [{"id": fid, "name": fname or fid, "count": cnt} for fid, fname, cnt in available_forms]
            campaign_options = [{"id": cid, "name": cname or cid, "count": cnt} for cid, cname, cnt in available_campaigns]
            viewing_company_row = {"id": viewing_company.id, "name": viewing_company.name} if viewing_company else None
            # 2026-09, foydalanuvchi so'rovi ("chala to'ldirilganlarni
            # alohida ro'yxatga olib tashlansin"): ism/telefon bo'sh
            # lidlar soni -- CRM sahifasidagi ogohlantirish banneri +
            # Excel yuklab olish havolasi uchun.
            incomplete_count = len(incomplete_leads.find_incomplete_leads(session, company_id=current_user.company_id))
    finally:
        session.close()
    period_label = _period_label(period, date_from, date_to)
    return render_template(
        "leads.html", leads=rows, status_filter=status_filter, search_q=search_q, status_group=status_group,
        form_ids=form_ids, source_filters=source_filters, campaign_ids=campaign_ids,
        period=period, period_label=period_label, date_from=date_from or "", date_to=date_to or "",
        form_options=form_options, campaign_options=campaign_options, source_labels=_LEAD_SOURCE_LABELS,
        page=page, total_pages=total_pages, total_count=total_count,
        viewing_company=viewing_company_row,
        stages=stage_rows, stage_color_by_key=stage_color_by_key, stage_label_by_key=stage_label_by_key,
        leads_usage=leads_usage, incomplete_count=incomplete_count,
    )


@app.route("/sotilgan-xaridorlar")
@login_required
@module_required("leads")
def sold_customers_list():
    """"Sotilgan xaridorlar" -- CRM bo'limi ichidagi alohida sahifa (2026-08,
    foydalanuvchi so'rovi: "bo'limni almashtirib CRM qilib, ichiga sotilgan
    xaridorlar qo'shish kerak, 1-xarid/2-xarid filtr bilan").

    `/leads` sahifasidagi "Sotildi" filtri LEAD darajasida ishlaydi (bitta
    qator = bitta lead, hatto o'sha lead necha marta xarid qilgan bo'lsa
    ham) -- bu yerda esa HAR BIR XARID (`Sale`) alohida qator, shuning
    uchun "1-xarid" (birinchi marta xarid qilganlar) va "Takroriy xarid"
    (2-marta va undan ko'p xarid qilganlar) bo'yicha filtrlash mumkin.
    `Sale.sale_number` allaqachon mavjud -- har bir sotuv yozilganda
    "shu LEAD uchun nechinchi sotuv" avtomatik hisoblab qo'yiladi
    (multi-sale-per-lead funksiyasi, ilgari qo'shilgan)."""
    purchase_filter = request.args.get("purchase", "")  # "" | "1" | "2plus"
    search_q = request.args.get("q", "").strip()
    session = get_session()
    try:
        q = (
            session.query(Sale)
            .join(Lead, Sale.lead_id == Lead.id)
            .filter(Sale.is_returned == False, Sale.amount >= kpi_bonus.get_min_sale_amount(company_id=current_user.company_id))  # noqa: E712
            .order_by(Sale.sold_at.desc())
        )
        if purchase_filter == "1":
            q = q.filter(Sale.sale_number == 1)
        elif purchase_filter == "2plus":
            q = q.filter(Sale.sale_number > 1)
        if search_q:
            like = f"%{search_q}%"
            q = q.filter((Lead.full_name.ilike(like)) | (Lead.phone.ilike(like)) | (Lead.phone2.ilike(like)))
        sales = q.limit(500).all()
        rows = [{
            "id": s.id, "lead_id": s.lead_id,
            "full_name": (s.lead.full_name if s.lead else None) or "Noma'lum",
            "phone": s.lead.phone if s.lead else None,
            "manager_name": s.manager.full_name if s.manager else "—",
            "sale_number": s.sale_number, "amount": s.amount,
            "invoice_number": s.invoice_number, "sold_at": s.sold_at,
        } for s in sales]
        total_amount = sum(r["amount"] for r in rows)
    finally:
        session.close()
    return render_template(
        "sold_customers.html", sales=rows, purchase_filter=purchase_filter,
        search_q=search_q, total_amount=total_amount, total_count=len(rows),
    )


@app.route("/leads/new", methods=["GET", "POST"])
@login_required
@module_required("leads")
def lead_new():
    # 2026-10 TUZATISH ("lid qo'shsam menejerlarga ko'rinmayapti"): platforma
    # egasi BOSHQA kompaniyaning CRM'ini (`/leads?company_id=X`) ko'rib turib
    # "+ Yangi lead" bossa, lid ILGARI egasining O'Z kompaniyasiga yozilardi --
    # X kompaniyasining menejerlari uni hech qachon ko'rmasdi. Endi lid aynan
    # ko'rilayotgan kompaniyaga yoziladi, mas'ul menejer tanlanadi va unga
    # (yoki biriktirilmagan bo'lsa -- barcha menejerlarga) Telegram xabari boradi.
    target_company_id = current_user.company_id
    requested = request.values.get("company_id", type=int)
    if requested and _is_platform_owner():
        target_company_id = requested
    session = get_session()
    try:
        with db.scoped_as(target_company_id):
            managers = (
                session.query(Manager)
                .filter(Manager.company_id == target_company_id, Manager.is_active.is_(True))
                .order_by(Manager.role.desc(), Manager.full_name.asc())
                .all()
            )
            manager_opts = [{"id": m.id, "name": m.full_name or m.username} for m in managers]
            valid_ids = {m.id for m in managers}
            me = next((m for m in managers if m.username == current_user.username), None)
            default_manager_id = me.id if (me is not None and me.role != "admin") else None
            if request.method == "POST":
                full_name = request.form.get("full_name", "").strip()
                phone = request.form.get("phone", "").strip()
                phone2 = request.form.get("phone2", "").strip()
                email = request.form.get("email", "").strip()
                campaign_name = request.form.get("campaign_name", "").strip()
                adset_name = request.form.get("adset_name", "").strip()
                ad_name = request.form.get("ad_name", "").strip()
                assigned = request.form.get("assigned_manager_id", type=int)
                if assigned not in valid_ids:
                    assigned = default_manager_id
                if not full_name and not phone:
                    flash(lang_module.translate("crm.err_name_or_phone_required", g.lang), "error")
                else:
                    lead = Lead(
                        company_id=target_company_id,
                        full_name=full_name or None, phone=phone or None, phone2=phone2 or None, email=email or None,
                        campaign_name=campaign_name or None, adset_name=adset_name or None, ad_name=ad_name or None,
                        source="manual", status=_default_new_stage_key(session), assigned_manager_id=assigned,
                    )
                    session.add(lead)
                    session.commit()
                    lead_id = lead.id
                    threading.Thread(target=_notify_new_leads_safe, args=(target_company_id, [lead_id]), daemon=True).start()
                    flash(lang_module.translate("crm.lead_added_flash", g.lang), "success")
                    if target_company_id != current_user.company_id:
                        return redirect(url_for("leads_list", company_id=target_company_id))
                    return redirect(url_for("lead_detail", lead_id=lead_id))
    finally:
        session.close()
    return render_template(
        "lead_new.html", managers=manager_opts, default_manager_id=default_manager_id,
        company_id_param=target_company_id if target_company_id != current_user.company_id else None,
    )


def _default_new_stage_key(session) -> str:
    """Voronkaning birinchi ("yangi") bosqichi -- admin "new"ni qayta nomlagan
    bo'lsa ham lid to'g'ri ustunga tushsin."""
    try:
        keys = lead_analytics._new_stage_keys(session)
        return next(iter(keys)) if keys else "new"
    except Exception:  # noqa: BLE001
        return "new"


def _notify_new_leads_safe(company_id, lead_ids) -> None:
    try:
        import lead_notify
        lead_notify.notify_new_leads(company_id, lead_ids)
    except Exception:  # noqa: BLE001
        logger.exception("Yangi lid bildirishnomasi xatosi (company_id=%s)", company_id)


def _remember_deleted(stats: dict) -> None:
    """O'chirilgan Meta lidlari keyingi sync'da qaytib kelmasin (commit'dan keyin)."""
    for cid, mids in (stats.get("meta_ids_by_company") or {}).items():
        try:
            lead_sync.remember_deleted_meta_ids(cid, mids)
        except Exception:  # noqa: BLE001
            logger.exception("O'chirilgan Meta lid ID'larini eslab qolishda xato (company_id=%s)", cid)


def _delete_leads(session, leads) -> dict:
    """Lidlarni bog'langan yozuvlari bilan TO'G'RI o'chiradi (2026-10 tuzatish:
    ilgari faqat izohlar o'chirilardi -- holat tarixi (`LeadStatusEvent`, har
    holat o'zgarganda yoziladi), qo'ng'iroq, Meta hodisasi yoki IG suhbatiga
    bog'langan lidni PostgreSQL FK cheklovi o'chirtirmasdi va menejer xato
    ko'rardi).
      - izohlar, holat tarixi, bot eslatmalari -- lid bilan birga o'chadi;
      - qo'ng'iroqlar, Meta hodisalari, IG suhbatlari -- SAQLANADI, faqat lidga
        bog'lanishi uziladi (statistika buzilmaydi);
      - SOTUV bor lid o'chirilmaydi (pul/KPI yozuvi) -- `kept_with_sale`.
    Commit chaqiruvchida."""
    stats = {"deleted": 0, "kept_with_sale": 0}
    ids = [l.id for l in leads]
    if not ids:
        return stats
    with_sale = {x for (x,) in session.query(Sale.lead_id).filter(Sale.lead_id.in_(ids)).distinct()}
    del_ids = [i for i in ids if i not in with_sale]
    stats["kept_with_sale"] = len(with_sale)
    if not del_ids:
        return stats
    session.query(LeadNote).filter(LeadNote.lead_id.in_(del_ids)).delete(synchronize_session=False)
    session.query(LeadStatusEvent).filter(LeadStatusEvent.lead_id.in_(del_ids)).delete(synchronize_session=False)
    session.query(BotPrompt).filter(BotPrompt.lead_id.in_(del_ids)).delete(synchronize_session=False)
    session.query(CallRecord).filter(CallRecord.lead_id.in_(del_ids)).update({"lead_id": None}, synchronize_session=False)
    session.query(MetaEventLog).filter(MetaEventLog.lead_id.in_(del_ids)).update({"lead_id": None}, synchronize_session=False)
    session.query(IgDmConversation).filter(IgDmConversation.linked_lead_id.in_(del_ids)).update({"linked_lead_id": None}, synchronize_session=False)
    by_company: dict = {}
    for lead in leads:
        if lead.id in del_ids and lead.meta_lead_id:
            by_company.setdefault(lead.company_id, []).append(lead.meta_lead_id)
    stats["meta_ids_by_company"] = by_company  # commit'dan KEYIN `_remember_deleted` bilan eslab qolinadi
    for lead in leads:
        if lead.id in del_ids:
            session.delete(lead)
    stats["deleted"] = len(del_ids)
    logger.info("Lidlar o'chirildi: %s ta (user=%s, company=%s, ids=%s)",
                len(del_ids), getattr(current_user, "username", "?"), getattr(current_user, "company_id", None), del_ids[:50])
    return stats


@app.route("/analitika/lead-sync-now", methods=["POST"])
@login_required
@admin_required
def lead_sync_now():
    """Analitika -> "Lead-sync holati" -> "Hozir tekshirish": joriy kompaniya
    uchun lid sinxronizatsiyasini DARHOL ishga tushiradi va natijani ko'rsatadi
    (15 daqiqalik navbatni kutmasdan tashxis qo'yish uchun)."""
    company = _current_company()
    if company is None or not company.meta_page_id or not company.meta_access_token:
        flash(lang_module.translate("analytics.sync_not_connected", g.lang), "error")
        return redirect(url_for("analytics_page") + "#lead-sync")
    creds = lead_sync._CompanyCreds(
        id=company.id, meta_page_id=company.meta_page_id,
        meta_access_token=company.get_meta_access_token(), meta_ad_account_id=company.meta_ad_account_id,
    )
    try:
        res = lead_sync.sync_once(company=creds)
    except Exception as e:  # noqa: BLE001
        logger.exception("Qo'lda lead sync xatosi (company_id=%s)", company.id)
        flash(lang_module.translate("analytics.sync_failed", g.lang, error=meta_api.safe_error_message(e)), "error")
        return redirect(url_for("analytics_page") + "#lead-sync")
    if res.get("skipped"):
        flash(lang_module.translate("analytics.sync_busy", g.lang), "info")
    elif res.get("errors"):
        flash(lang_module.translate("analytics.sync_done_errors", g.lang, n=res.get("new_leads", 0)), "error")
    else:
        flash(lang_module.translate("analytics.sync_done", g.lang, n=res.get("new_leads", 0), forms=res.get("forms_checked", 0)), "success")
    return redirect(url_for("analytics_page") + "#lead-sync")


@app.route("/leads/<int:lead_id>/delete", methods=["POST"])
@login_required
@module_required("leads")
def lead_delete(lead_id):
    session = get_session()
    try:
        lead = session.get(Lead, lead_id)
        if lead:
            stats = _delete_leads(session, [lead])
            session.commit()
            _remember_deleted(stats)
            if stats["kept_with_sale"]:
                flash(lang_module.translate("crm.lead_delete_has_sale", g.lang), "error")
                return redirect(url_for("lead_detail", lead_id=lead_id))
            flash(lang_module.translate("crm.lead_deleted_flash", g.lang), "success")
        else:
            flash(lang_module.translate("crm.lead_not_found_flash", g.lang), "error")
    finally:
        session.close()
    return redirect(url_for("leads_list"))


@app.route("/leads/bulk-delete", methods=["POST"])
@login_required
@module_required("leads")
def leads_bulk_delete():
    """Ro'yxatda belgilangan lidlarni o'chirish (2026-10, foydalanuvchi so'rovi:
    "leadlani o'chirish huquqini berish kerak managerlarga"). Faqat joriy
    kompaniyaning lidlari (tenant filtri), bir martada ko'pi bilan 500 ta."""
    raw_ids = request.form.getlist("lead_ids")
    ids = [int(x) for x in raw_ids if str(x).isdigit()][:500]
    back = request.form.get("next") or url_for("leads_list")
    if not back.startswith("/") or back.startswith("//") or "\\" in back:
        back = url_for("leads_list")
    if not ids:
        flash(lang_module.translate("crm.bulk_delete_none", g.lang), "error")
        return redirect(back)
    session = get_session()
    try:
        leads = session.query(Lead).filter(Lead.id.in_(ids)).all()
        stats = _delete_leads(session, leads)
        session.commit()
        _remember_deleted(stats)
    finally:
        session.close()
    if stats["deleted"]:
        flash(lang_module.translate("crm.bulk_deleted", g.lang, n=stats["deleted"]), "success")
    if stats["kept_with_sale"]:
        flash(lang_module.translate("crm.bulk_kept_sale", g.lang, n=stats["kept_with_sale"]), "error")
    return redirect(back)


ALLOWED_IMPORT_EXTENSIONS = (".xlsx", ".xlsm", ".csv")

# ---------------------------------------------------------------------------
# Excel/CSV import -- "aqlli" ustun aniqlash (2026-08)
#
# Real hayotda import qilinadigan fayllar juda xilma-xil bo'ladi:
#   1. Meta Ads Manager'ning O'ZI eksport qilgan xom CSV -- odatda UTF-16
#      kodlash + TAB bilan ajratilgan, ustun nomlari "phone_number",
#      "ismingizni_kiriting!" kabi FORMA SAVOLI nomiga qarab o'zgaruvchan,
#      ID'lar "ag:"/"as:"/"c:"/"f:"/"l:" prefiks bilan, telefon esa "p:" bilan.
#   2. Admin/menejer o'zi tuzgan Excel jadval -- ustun sarlavhasi UMUMAN
#      YO'Q, faqat qatorlar (hudud, maydon, ism, telefon, telefon).
#   3. Oddiy "full_name, phone, email" ustunli oddiy jadval.
#
# Shu funksiyalar UCHALASINI HAM avtomatik tanib, faqat CRM'ga kerakli
# maydonlarni (ism, telefon -- ba'zan ikkitagacha, email, kampaniya
# atributsiyasi) ajratib oladi -- boshqa ustunlar (hudud, maydon va h.k.)
# yo'qotilmaydi, `quality_note`ga qo'shimcha kontekst sifatida yoziladi.
# ---------------------------------------------------------------------------

_NAME_HINTS = ("full_name", "full name", "ism", "fio", "f.i.o", "familiya", "имя", "фио", "name")
_PHONE_HINTS = ("phone", "telefon", "tel", "raqam", "nomer", "номер", "тел")
_ADDITIONAL_PHONE_HINTS = ("qoshimcha", "qo'shimcha", "additional", "extra", "second", "ikkinchi")
_EMAIL_HINTS = ("email", "e-mail", "почта", "pochta")
_KNOWN_HEADER_TOKENS = (
    "phone", "email", "campaign", "adset", "ad_name", "ad name", "form",
    "created_time", "lead_status", "ism", "full_name", "name", "telefon",
    "kampaniya", "platform", "is_organic", "id",
)


def _import_norm_header(h) -> str:
    return str(h or "").strip().lower()


def _import_looks_like_header_row(cells) -> bool:
    """Birinchi qator SARLAVHA (ustun nomlari) ekanligini aniqlaydi -- agar
    kamida 2 ta ma'lum kalit so'z uchrasa VA hech bir katakda uzun (7+)
    raqam ketma-ketligi (telefon/ID'ga o'xshash) bo'lmasa."""
    joined = " ".join(_import_norm_header(c) for c in cells)
    hits = sum(1 for tok in _KNOWN_HEADER_TOKENS if tok in joined)
    has_long_digit_run = any(re.search(r"\d{7,}", str(c or "")) for c in cells)
    return hits >= 2 and not has_long_digit_run


def _import_clean_phone_raw(raw):
    if raw is None:
        return None
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    s = str(raw).strip()
    if not s:
        return None
    # Excel/openpyxl butun sonli katakni ba'zan "900446000.0" ko'rinishida
    # STRINGga aylantirib beradi (bizga kelguncha) -- ".0"ni olib tashlaymiz,
    # aks holda keyingi raqam tozalashda soxta qo'shimcha "0" paydo bo'ladi.
    if re.fullmatch(r"\d+\.0", s):
        s = s[:-2]
    if s.lower().startswith("p:"):
        s = s[2:]
    return s


def _import_normalize_phone(raw):
    """Turli formatdagi telefon qiymatini (xom raqam, "p:" prefiksli,
    tire/bo'sh joy/vergul bilan yozilgan) imkon qadar "+998XXXXXXXXX"
    ko'rinishiga keltiradi. Aniqlab bo'lmasa, faqat raqamlarni qoldirib
    qaytaradi (yo'qotmaslik uchun)."""
    s = _import_clean_phone_raw(raw)
    if not s:
        return None
    has_plus = s.strip().startswith("+")
    digits = re.sub(r"\D", "", s)
    if len(digits) < 7:
        return None
    if has_plus:
        return "+" + digits
    if digits.startswith("998") and len(digits) >= 12:
        return "+" + digits[:12]
    if len(digits) == 9:
        return "+998" + digits
    if len(digits) in (12, 13) and digits.startswith("998"):
        return "+" + digits
    return digits


def _import_phone_key9(normalized):
    if not normalized:
        return None
    digits = re.sub(r"\D", "", normalized)
    return digits[-9:] if len(digits) >= 9 else (digits or None)


def _import_strip_id_prefix(raw):
    """Meta CSV eksportidagi "ag:123", "as:123", "c:123", "f:123", "l:123"
    prefikslarini olib tashlaydi -- shundagina bu ID'lar Meta API orqali
    olingan haqiqiy kampaniya/adset/ad ID'lari bilan MOS TUSHADI (aks holda
    dashboard'da bu lidlar hech qanday kampaniyaga bog'lanmay qoladi)."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if ":" in s:
        prefix, rest = s.split(":", 1)
        if prefix.lower() in ("ag", "as", "c", "f", "l") and rest:
            return rest
    return s


def _import_looks_phoneish(value) -> bool:
    s = _import_clean_phone_raw(value)
    if not s:
        return False
    if s.strip().startswith(("+", "p:")):
        return True
    digits = re.sub(r"\D", "", s)
    return 7 <= len(digits) <= 13 and len(digits) >= len(re.sub(r"[\s]", "", s)) - 3


def _import_looks_nameish(value) -> bool:
    s = str(value or "").strip()
    if not (2 <= len(s) <= 60):
        return False
    if _import_looks_phoneish(value):
        return False
    # Haqiqiy ism/familiyada deyarli hech qachon pastki chiziq, qavs yoki
    # o'lchov belgisi bo'lmaydi -- bular ko'pincha forma javobi KATEGORIYASI
    # (masalan "toshkent_shahri", "50-150_m²") bo'ladi, ism emas.
    if any(ch in s for ch in ("_", "(", ")", "²", "%")):
        return False
    letters = sum(1 for ch in s if ch.isalpha())
    return letters >= max(2, len(s) * 0.5)


def _import_read_rows(file):
    """Faylni (CSV yoki Excel) universal o'qiydi -- CSV uchun kodlashni
    (UTF-8/UTF-16, BOM bilan yoki bo'lmasa) va ajratuvchini (tab/vergul/
    nuqta-vergul) avtomatik aniqlaydi. Qaytaradi: list[list[str|None]]."""
    filename = file.filename.lower()
    if filename.endswith(".csv"):
        raw = file.stream.read()
        text = None
        if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
            text = raw.decode("utf-16", errors="replace")
        else:
            null_ratio = raw[:2000].count(0) / max(1, len(raw[:2000]))
            if null_ratio > 0.15:  # BOM'siz UTF-16 -- ko'p 0x00 baytlar bo'ladi
                try:
                    text = raw.decode("utf-16-le", errors="replace")
                except Exception:
                    text = None
        if text is None:
            text = raw.decode("utf-8-sig", errors="ignore")

        sample = text[:4096]
        delimiter = "\t" if sample.count("\t") > sample.count(",") else ","
        if sample.count(";") > sample.count(delimiter):
            delimiter = ";"

        import csv, io
        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        return [list(r) for r in reader]
    else:
        import openpyxl
        wb = openpyxl.load_workbook(file, data_only=True)
        ws = wb.active
        return [[c.value for c in row] for row in ws.iter_rows()]


def _import_resolve_columns(rows):
    """Fayl qatorlarini tahlil qilib, har bir CRM maydoni (ism, asosiy
    telefon, qo'shimcha telefon, email, kampaniya/adset/ad/forma, ID,
    yaratilgan vaqt) qaysi ustun indeksida ekanligini topadi. Qaytaradi:
    (col_map: dict, data_rows: list[list], used_header: bool)."""
    if not rows:
        return {}, [], False

    header_cells = rows[0]
    has_header = _import_looks_like_header_row(header_cells)
    col_map = {}

    if has_header:
        header = [_import_norm_header(h) for h in header_cells]

        def find_exact(*names):
            for n in names:
                if n in header:
                    return header.index(n)
            return None

        def find_substr(hints, exclude_idx=()):
            for i, h in enumerate(header):
                if i in exclude_idx:
                    continue
                if any(hint in h for hint in hints):
                    return i
            return None

        col_map["meta_lead_id"] = find_exact("id")
        col_map["created_time"] = find_exact("created_time", "created time")
        col_map["campaign"] = find_exact("campaign_name", "campaign", "kampaniya")
        col_map["campaign_id"] = find_exact("campaign_id")
        col_map["adset"] = find_exact("adset_name", "adset", "reklama guruhi")
        col_map["adset_id"] = find_exact("adset_id")
        col_map["ad"] = find_exact("ad_name", "ad")
        col_map["ad_id"] = find_exact("ad_id")
        col_map["form"] = find_exact("form_name")

        # Ism/telefon/email'ni Meta'ning O'ZI ATTRIBUTSIYA UCHUN ishlatadigan
        # ad_name/adset_name/campaign_name/form_name ustunlari bilan
        # ARALASHTIRIB YUBORMASLIK uchun -- ular allaqachon band qilingan
        # indekslarni QIDIRUVDAN chiqarib tashlaymiz ("ad_name" ichida ham
        # "name" so'zi bor, lekin bu odam ismi emas).
        reserved = {
            i for i in (
                col_map["meta_lead_id"], col_map["created_time"],
                col_map["campaign"], col_map["campaign_id"],
                col_map["adset"], col_map["adset_id"],
                col_map["ad"], col_map["ad_id"], col_map["form"],
            ) if i is not None
        }

        idx_name = find_exact("full_name", "full name") or find_substr(_NAME_HINTS, exclude_idx=reserved)
        col_map["name"] = idx_name
        if idx_name is not None:
            reserved.add(idx_name)

        # Asosiy telefon: aniq "phone"/"phone_number" nomli ustun ustunroq --
        # "qo'shimcha"/"additional" so'zi bilan boshlanmagan birinchi moslik.
        primary_phone = find_exact("phone", "phone_number", "telefon")
        if primary_phone is None:
            for i, h in enumerate(header):
                if i in reserved or any(hint in h for hint in _ADDITIONAL_PHONE_HINTS):
                    continue
                if any(hint in h for hint in _PHONE_HINTS):
                    primary_phone = i
                    break
        col_map["phone"] = primary_phone
        if primary_phone is not None:
            reserved.add(primary_phone)

        secondary_phone = None
        for i, h in enumerate(header):
            if i in reserved:
                continue
            if any(hint in h for hint in _PHONE_HINTS):
                secondary_phone = i
                break
        col_map["phone2"] = secondary_phone
        if secondary_phone is not None:
            reserved.add(secondary_phone)

        col_map["email"] = find_substr(_EMAIL_HINTS, exclude_idx=reserved)
        return col_map, rows[1:], True

    # --- Sarlavhasiz fayl: ustunlarni QIYMATLARGA qarab taxmin qilamiz ---
    data_rows = rows
    sample = data_rows[:25]
    n_cols = max((len(r) for r in sample), default=0)
    phone_scores = []
    phone_normalized_ratio = []
    name_scores = []
    for c in range(n_cols):
        vals = [r[c] for r in sample if c < len(r) and r[c] not in (None, "")]
        if not vals:
            phone_scores.append(0.0)
            phone_normalized_ratio.append(0.0)
            name_scores.append(0.0)
            continue
        phone_scores.append(sum(1 for v in vals if _import_looks_phoneish(v)) / len(vals))
        phone_normalized_ratio.append(
            sum(1 for v in vals if str(v).strip().startswith(("+", "p:"))) / len(vals)
        )
        name_scores.append(sum(1 for v in vals if _import_looks_nameish(v)) / len(vals))

    phone_candidates = [i for i, s in enumerate(phone_scores) if s >= 0.6]
    phone_candidates.sort(key=lambda i: (phone_normalized_ratio[i], phone_scores[i]), reverse=True)
    col_map["phone"] = phone_candidates[0] if phone_candidates else None
    col_map["phone2"] = phone_candidates[1] if len(phone_candidates) > 1 else None

    name_candidates = [
        i for i, s in enumerate(name_scores)
        if s >= 0.6 and i not in phone_candidates
    ]
    name_candidates.sort(key=lambda i: name_scores[i], reverse=True)
    col_map["name"] = name_candidates[0] if name_candidates else None

    for key in ("meta_lead_id", "created_time", "campaign", "campaign_id",
                "adset", "adset_id", "ad", "ad_id", "form", "email"):
        col_map[key] = None

    col_map["_leftover_cols"] = [
        i for i in range(n_cols)
        if i not in (col_map["phone"], col_map["phone2"], col_map["name"])
    ]
    return col_map, data_rows, False


def _import_get_cell(row, idx):
    if idx is None or idx >= len(row):
        return None
    v = row[idx]
    if v is None:
        return None
    v = str(v).strip()
    return v or None


@app.route("/leads/import", methods=["GET", "POST"])
@login_required
@module_required("leads")
def leads_import():
    if request.method == "POST":
        file = request.files.get("file")
        if not file or not file.filename.lower().endswith(ALLOWED_IMPORT_EXTENSIONS):
            flash("Fayl tanlanmadi yoki format noto'g'ri (.xlsx yoki .csv kerak).", "error")
            return redirect(url_for("leads_import"))

        try:
            rows = _import_read_rows(file)
        except Exception as e:
            flash(f"Faylni o'qishda xatolik: {e}", "error")
            return redirect(url_for("leads_import"))

        if not rows:
            flash("Fayl bo'sh.", "error")
            return redirect(url_for("leads_import"))

        col_map, data_rows, used_header = _import_resolve_columns(rows)

        if col_map.get("name") is None and col_map.get("phone") is None:
            flash(
                "Faylda ism yoki telefon ustunini aniqlab bo'lmadi -- fayl formatini "
                "tekshiring yoki ustun sarlavhalarini qo'shing (masalan: Ism, Telefon).",
                "error",
            )
            return redirect(url_for("leads_import"))

        session = get_session()
        added = 0
        skipped = 0
        seen_keys_this_file = set()
        try:
            for r in data_rows:
                if not any(c not in (None, "") for c in r):
                    continue

                full_name = _import_get_cell(r, col_map.get("name"))
                phone_raw = _import_get_cell(r, col_map.get("phone"))
                phone2_raw = _import_get_cell(r, col_map.get("phone2"))
                email = _import_get_cell(r, col_map.get("email"))

                phone = _import_normalize_phone(phone_raw)
                phone2 = _import_normalize_phone(phone2_raw)
                key9 = _import_phone_key9(phone)
                key9_2 = _import_phone_key9(phone2)

                # Agar asosiy ustunda telefon topilmasa, lekin qo'shimcha
                # ustunda bor bo'lsa -- shuni asosiy sifatida ishlatamiz
                # (masalan sarlavhasiz faylda ikkinchi ustun ko'proq
                # "p:"/"+" bilan normallashgan bo'lsa ham, birinchisida
                # qiymat bo'lmasligi mumkin).
                if not phone and phone2:
                    phone, key9 = phone2, key9_2
                    phone2, key9_2 = None, None

                if not full_name and not phone:
                    skipped += 1
                    continue

                if key9:
                    if key9 in seen_keys_this_file:
                        skipped += 1
                        continue
                    existing = session.query(Lead).filter(
                        Lead.phone.ilike(f"%{key9}%") | Lead.phone2.ilike(f"%{key9}%")
                    ).first()
                    if existing:
                        skipped += 1
                        continue
                    seen_keys_this_file.add(key9)

                meta_lead_id = _import_strip_id_prefix(_import_get_cell(r, col_map.get("meta_lead_id")))
                if meta_lead_id:
                    if session.query(Lead).filter_by(meta_lead_id=meta_lead_id).first():
                        skipped += 1
                        continue

                created_time_raw = _import_get_cell(r, col_map.get("created_time"))
                lead_created_time = None
                if created_time_raw:
                    try:
                        lead_created_time = dt.datetime.strptime(created_time_raw[:19], "%Y-%m-%dT%H:%M:%S")
                    except ValueError:
                        lead_created_time = None

                # 2026-09, foydalanuvchi so'rovi: "ikkita nomerdan bittasi
                # tushmayapti" -- avval faylning ikkinchi telefon ustuni
                # faqat `quality_note` ichiga erkin matn sifatida yozilardi
                # (qidirib bo'lmaydi, qo'ng'iroq/kartochkada alohida
                # ko'rinmasdi). Endi `Lead.phone2` ustunida saqlanadi --
                # Meta lead-sync bilan bir xil (`lead_sync.py`).
                lead_phone2 = phone2 if (phone2 and key9_2 and key9_2 != key9) else None
                quality_note = None
                if not used_header:
                    leftover = [
                        _import_get_cell(r, i) for i in col_map.get("_leftover_cols", [])
                    ]
                    leftover = [v for v in leftover if v]
                    if leftover:
                        extra_note = "Import qo'shimcha ma'lumot: " + " | ".join(leftover[:4])
                        quality_note = f"{quality_note}\n{extra_note}" if quality_note else extra_note

                lead = Lead(
                    company_id=current_user.company_id,
                    meta_lead_id=meta_lead_id,
                    campaign_id=_import_strip_id_prefix(_import_get_cell(r, col_map.get("campaign_id"))),
                    campaign_name=_import_get_cell(r, col_map.get("campaign")),
                    adset_id=_import_strip_id_prefix(_import_get_cell(r, col_map.get("adset_id"))),
                    adset_name=_import_get_cell(r, col_map.get("adset")),
                    ad_id=_import_strip_id_prefix(_import_get_cell(r, col_map.get("ad_id"))),
                    ad_name=_import_get_cell(r, col_map.get("ad")),
                    form_name=_import_get_cell(r, col_map.get("form")),
                    full_name=full_name, phone=phone or phone_raw, phone2=lead_phone2, email=email,
                    quality_note=quality_note,
                    lead_created_time=lead_created_time,
                    source="import", status="new",
                )
                session.add(lead)
                added += 1
            session.commit()
        finally:
            session.close()
        flash(f"{added} ta lead import qilindi, {skipped} ta o'tkazib yuborildi (bo'sh yoki dublikat).", "success")
        return redirect(url_for("leads_list"))

    return render_template("leads_import.html")


@app.route("/leads/chala-toldirilganlar.xlsx")
@login_required
@module_required("leads")
def leads_incomplete_export():
    """2026-09, foydalanuvchi so'rovi ("agar xom to'ltirilgan bo'lsa,
    alohida excel qilinsin... ismi, nomeri bo'lsin va chala to'ldirgani
    bo'lsin... lyuboy kompaniyada shunaqa bo'lsa, hamma kompaniya uchun"):
    joriy kompaniyaning ism/telefon MAYDONI BO'SH bo'lgan lidlarini bitta
    Excel faylga yig'ib, yuklab olishga beradi -- standart tenant-scoping
    (before_request) tufayli AVTOMATIK ravishda faqat joriy kompaniyaga
    tegishli lidlarni ko'radi, alohida kod yozmasdan har qanday kompaniya
    uchun ishlaydi."""
    session = get_session()
    try:
        leads = incomplete_leads.find_incomplete_leads(session, company_id=current_user.company_id)
        company_row = session.get(Company, current_user.company_id) if current_user.company_id else None
        company_name = company_row.name if company_row else ""
        xlsx_bytes = incomplete_leads.build_incomplete_leads_workbook(leads, company_name=company_name)
    finally:
        session.close()
    filename = incomplete_leads.incomplete_leads_filename(company_name)
    return Response(
        xlsx_bytes,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/leads/<int:lead_id>", methods=["GET", "POST"])
@login_required
@module_required("leads")
def lead_detail(lead_id):
    session = get_session()
    try:
        lead = session.get(Lead, lead_id)
        if not lead:
            flash(lang_module.translate("crm.lead_not_found_flash", g.lang), "error")
            return redirect(url_for("leads_list"))

        custom_fields = session.query(CustomField).filter_by(is_active=True).order_by(CustomField.sort_order).all()
        stages = _active_funnel_stages(session)
        stage_by_key = {s.key: s for s in stages}

        if request.method == "POST":
            form_action = request.form.get("form_action", "update")
            manager_row = session.query(Manager).filter_by(username=current_user.username).first()

            # --- Yangi sotuv qo'shish (1-sotuv, 2-sotuv, ...) -- lead allaqachon
            # "sotildi" bosqichida bo'lsa ham, keyingi xaridlarni alohida
            # qo'shish uchun mustaqil kichik forma. ---
            if form_action == "add_sale":
                amount_raw = request.form.get("amount", "").strip()
                invoice_number = request.form.get("invoice_number", "").strip() or None
                try:
                    amount = float(amount_raw)
                except ValueError:
                    amount = None
                if not amount or amount <= 0:
                    flash("Sotuv summasini to'g'ri kiriting.", "error")
                else:
                    existing_count = session.query(Sale).filter_by(lead_id=lead.id).count()
                    session.add(Sale(
                        company_id=lead.company_id,
                        lead_id=lead.id,
                        manager_id=(manager_row.id if manager_row else lead.assigned_manager_id),
                        sale_number=existing_count + 1,
                        amount=amount,
                        invoice_number=invoice_number,
                        sold_at=dt.datetime.utcnow(),
                    ))
                    sold_key = _sold_stage_key(stages)
                    current_category = stage_by_key[lead.status].category if lead.status in stage_by_key else None
                    if sold_key and current_category != "sold":
                        lead.status = sold_key
                    if manager_row and not lead.assigned_manager_id:
                        lead.assigned_manager_id = manager_row.id
                    session.flush()
                    _recompute_lead_sale_total(session, lead)
                    session.commit()
                    meta_events.dispatch_purchase_event(session, lead, value=amount, event_id_suffix=f"-{existing_count + 1}")
                    flash(f"{existing_count + 1}-sotuv qo'shildi.", "success")
                return redirect(url_for("lead_detail", lead_id=lead.id) + "#sales")

            # --- Sotuvni "qaytarilgan" (vozvrat) deb belgilash -- faqat admin,
            # chunki bu KPI/bonus hisobidan sotuvni butunlay chiqarib tashlaydi.
            # MUHIM: bu "bekor qilish" (pastdagi `delete_sale`) BILAN BIR XIL
            # EMAS -- "qaytarilgan" yozuv bazada QOLADI (mijoz haqiqatan xarid
            # qilib, keyin qaytargani haqidagi tarix), "bekor qilish" esa
            # xato kiritilgan yozuvni BUTUNLAY o'chiradi. ---
            if form_action == "mark_returned":
                if current_user.role != "admin":
                    flash("Faqat admin sotuvni qaytarilgan deb belgilay oladi.", "error")
                else:
                    sale_id = request.form.get("sale_id", "")
                    sale = session.get(Sale, int(sale_id)) if sale_id.isdigit() else None
                    if sale and sale.lead_id == lead.id:
                        sale.is_returned = True
                        sale.returned_at = dt.datetime.utcnow()
                        session.flush()
                        _recompute_lead_sale_total(session, lead)
                        session.commit()
                        flash("Sotuv qaytarilgan deb belgilandi -- KPI/bonus hisobidan chiqarildi.", "success")
                    else:
                        flash("Sotuv topilmadi.", "error")
                return redirect(url_for("lead_detail", lead_id=lead.id) + "#sales")

            # --- Sotuvni BEKOR QILISH (2026-08, foydalanuvchi so'rovi) --
            # xato kiritilgan sotuv yozuvini bazadan BUTUNLAY o'chiradi (vozvrat
            # emas -- iz qolmaydi). Faqat admin, chunki qaytarib bo'lmaydi. ---
            if form_action == "delete_sale":
                if current_user.role != "admin":
                    flash("Faqat admin sotuvni bekor qila oladi.", "error")
                else:
                    sale_id = request.form.get("sale_id", "")
                    sale = session.get(Sale, int(sale_id)) if sale_id.isdigit() else None
                    if sale and sale.lead_id == lead.id:
                        session.delete(sale)
                        session.flush()
                        _recompute_lead_sale_total(session, lead)
                        session.commit()
                        flash("Sotuv bekor qilindi (butunlay o'chirildi).", "success")
                    else:
                        flash("Sotuv topilmadi.", "error")
                return redirect(url_for("lead_detail", lead_id=lead.id) + "#sales")

            # --- Asosiy forma: status/izoh/ism-familiya/kvalifikatsiya ---
            # ESLATMA: sotuv summasi bu yerdan ENDI kiritilmaydi (avval "Birinchi
            # sotuv summasi" maydoni shu yerda ham bor edi, "Sotuvlar" bo'limidagi
            # forma bilan ikkilanib, chalkashlik keltirib chiqargan -- endi sotuv
            # FAQAT "Sotuvlar" bo'limidagi `add_sale` formasi orqali qo'shiladi).
            new_status = request.form.get("status")
            note_text = request.form.get("note", "").strip()

            # Asosiy ma'lumotlar (ism/telefon/email) ham shu formadan tahrirlanadi --
            # bo'sh yuborilsa eskisi saqlanadi (majburiy emas, chunki ba'zi lidlarda
            # boshidanoq email bo'lmasligi mumkin).
            new_full_name = request.form.get("full_name", "").strip()
            new_phone = request.form.get("phone", "").strip()
            new_phone2 = request.form.get("phone2", "").strip()
            new_email = request.form.get("email", "").strip()
            if "full_name" in request.form:
                lead.full_name = new_full_name or None
            if "phone" in request.form:
                lead.phone = new_phone or None
            if "phone2" in request.form:
                lead.phone2 = new_phone2 or None
            if "email" in request.form:
                lead.email = new_email or None

            status_before_save = lead.status
            old_category = stage_by_key[lead.status].category if lead.status in stage_by_key else None

            # 2026-09 TUZATISH (CAPI/daromad xatosi): "Holat" ro'yxatidan
            # to'g'ridan-to'g'ri "sotildi" kategoriyasidagi bosqichni tanlab
            # saqlash mumkin edi -- HECH QANDAY `Sale` yozuvisiz (sotuv
            # summasi FAQAT pastdagi "Sotuvlar" bo'limining `add_sale`
            # formasi orqali qo'shiladi, 3045-qatordagi eslatmaga qarang).
            # Natijada: (1) lead dashboard/oylik hisobotda "sotilgan" deb
            # sanalmaydi (`lead.sale_amount` bo'sh qoladi), (2) Meta CAPI'ga
            # QIYMATSIZ Purchase hodisasi yuboriladi (`meta_events.
            # dispatch_purchase_event(..., value=None)` -- algoritm uchun
            # deyarli foydasiz signal, chunki summasiz "sotib oldi" degan
            # signal bilan "o'xshash odamlarni qidir" ishlamaydi). Endi:
            # agar bu leadda HALI birorta haqiqiy (qaytarilmagan) sotuv
            # yozuvi bo'lmasa, to'g'ridan-to'g'ri "sotildi"ga o'tishga yo'l
            # qo'yilmaydi.
            new_category_check = stage_by_key[new_status].category if new_status in stage_by_key else old_category
            if (
                new_status in stage_by_key
                and new_category_check == "sold"
                and old_category != "sold"
                and not lead.sale_amount
            ):
                flash(
                    "\"Sotildi\" holatiga o'tish uchun avval pastdagi \"Sotuvlar\" "
                    "bo'limidan sotuv summasini kiriting -- summasiz sotuv daromad "
                    "hisobotlarida va Meta CAPI signalida ko'rinmay qoladi.",
                    "error",
                )
                new_status = lead.status  # holatni o'zgartirmaymiz

            if new_status in stage_by_key:
                lead.status = new_status

            # --- Qayta aloqa (follow-up) -- menejer shu lead bilan
            # gaplashganda "qachon yana bog'lanish kerak"ni shu yerda
            # belgilaydi. Sana maydoni bo'sh yuborilsa -- qayta aloqa
            # bekor qilinadi (rejalashtirilmagan holatga qaytadi). ---
            if "next_contact_date" in request.form:
                next_contact_before = lead.next_contact_at
                next_contact_raw = request.form.get("next_contact_date", "").strip()
                if next_contact_raw:
                    try:
                        lead.next_contact_at = dt.datetime.strptime(next_contact_raw, "%Y-%m-%d")
                    except ValueError:
                        flash("Qayta aloqa sanasi noto'g'ri formatda -- saqlanmadi.", "error")
                else:
                    lead.next_contact_at = None
                lead.next_contact_note = request.form.get("next_contact_note", "").strip() or None
                # 2026-09, foydalanuvchi so'rovi ("qayta aloqaga majburiy
                # eslatish"): menejer sanani o'zgartirsa (yangi belgilasa,
                # o'zgartirsa yoki bekor qilsa) -- bu "men harakat qildim"
                # degani, shuning uchun kun davomidagi takroriy eslatish
                # hisoblagichi nolga qaytadi (scheduler.py: job_followup_reminders).
                if lead.next_contact_at != next_contact_before:
                    lead.followup_reminder_count = 0
                    lead.followup_last_reminded_at = None

            if custom_fields:
                try:
                    extra = json.loads(lead.extra_data) if lead.extra_data else {}
                except (TypeError, ValueError):
                    extra = {}
                for cf in custom_fields:
                    val = request.form.get(f"cf_{cf.key}", "").strip()
                    if val:
                        extra[cf.key] = val
                    elif cf.key in extra:
                        extra.pop(cf.key)
                lead.extra_data = json.dumps(extra, ensure_ascii=False)

            if note_text:
                session.add(LeadNote(company_id=lead.company_id, lead_id=lead.id, manager_id=manager_row.id if manager_row else None, text=note_text))
            if manager_row and not lead.assigned_manager_id:
                lead.assigned_manager_id = manager_row.id

            # 2026-09, foydalanuvchi so'rovi ("bitta menejer nechta odam
            # bilan kuniga lead bilan gaplashyapti... to'liq ma'lumot"):
            # `Lead.status` faqat JORIY holatni bildiradi -- "bugun
            # nechta lead bilan gaplashildi" kabi kunlik hisobotni
            # hisoblash uchun HAR BIR saqlashning o'zi audit-jurnalga
            # yoziladi (status o'zgarmagan, faqat izoh qo'shilgan holatlar
            # ham -- bu ham "gaplashish" hisoblanadi). `manager_reporting.py`
            # shu jadvaldan hisoblaydi.
            session.add(LeadStatusEvent(
                company_id=lead.company_id, lead_id=lead.id,
                manager_id=(manager_row.id if manager_row else None),
                old_status=status_before_save, new_status=lead.status,
                note=(note_text or None), source="web",
            ))

            session.flush()
            _recompute_lead_sale_total(session, lead)
            session.commit()

            # --- CAPI signal: lead yangi kategoriyaga o'tganda Meta'ga qayta
            # aloqa yuboriladi (faqat HAQIQIY o'tishda -- qayta saqlashda
            # takrorlanmasin uchun eski/yangi kategoriya solishtiriladi). ---
            new_category = stage_by_key[new_status].category if new_status in stage_by_key else old_category
            if new_status in stage_by_key and new_category != old_category:
                if new_category == "qualified":
                    meta_events.dispatch_qualified_lead_event(session, lead)
                elif new_category == "sold" and not session.query(Sale).filter_by(lead_id=lead.id).count():
                    # 2026-10: har bir `Sale` qo'shilganda Purchase ALLAQACHON
                    # (o'z event_id bilan) yuborilgan -- holatni qayta "Sotildi"ga
                    # o'tkazish ikkinchi, ortiqcha Purchase yubormasin (Meta'da
                    # sotuvlar soni/daromad ikki baravar ko'rinardi).
                    meta_events.dispatch_purchase_event(session, lead, value=lead.sale_amount)

            flash(lang_module.translate("common.saved_flash", g.lang), "success")
            return redirect(url_for("leads_list"))

        sales = session.query(Sale).filter_by(lead_id=lead.id).order_by(Sale.sale_number.asc()).all()
        sales_view = [{
            "id": s.id, "sale_number": s.sale_number, "amount": s.amount, "sold_at": s.sold_at,
            "is_returned": s.is_returned, "manager": (s.manager.full_name or s.manager.username) if s.manager else "—",
        } for s in sales]
        notes = session.query(LeadNote).filter_by(lead_id=lead.id).order_by(LeadNote.created_at.desc()).all()
        try:
            extra = json.loads(lead.extra_data) if lead.extra_data else {}
        except (TypeError, ValueError):
            extra = {}
        custom_fields_view = [{
            "key": cf.key, "label": cf.label, "field_type": cf.field_type,
            "options": [o.strip() for o in (cf.options or "").split(",") if o.strip()],
            "value": extra.get(cf.key, ""),
        } for cf in custom_fields]
        lead_view = {
            "id": lead.id, "full_name": lead.full_name, "phone": lead.phone, "phone2": lead.phone2,
            "email": lead.email, "campaign_name": lead.campaign_name,
            "adset_name": lead.adset_name, "ad_name": lead.ad_name, "source": lead.source,
            "status": lead.status, "quality_note": lead.quality_note,
            "sale_amount": lead.sale_amount, "created_at": lead.created_at,
            "assigned_manager": lead.assigned_manager.full_name if lead.assigned_manager else None,
            "next_contact_at": lead.next_contact_at, "next_contact_note": lead.next_contact_note,
        }
        # 2026-09, foydalanuvchi so'rovi: "hamma savolga javobi tushadigan
        # bo'lsin" -- Meta forma'da admin qo'shgan, kod tanib olmaydigan
        # BOSHQA savol/javob bo'lsa, shularni ham ko'rsatamiz (masalan
        # ikkinchi/qo'shimcha telefon `phone2`ga alohida chiqadi, undan
        # boshqasi shu yerda).
        other_answers = lead_sync.other_form_answers(
            lead.raw_field_data, exclude_values=[lead.full_name, lead.phone, lead.phone2, lead.email],
        )
        stages_view = [{"key": s.key, "label": s.label, "color": s.color} for s in stages]
        # lead.status hozirgi faol bosqichlar ro'yxatida bo'lmasligi mumkin
        # (masalan admin o'sha bosqichni keyinchalik o'chirgan/nofaol qilgan) --
        # baribir badge/select'da to'g'ri ko'rinishi uchun ro'yxatga qo'shib qo'yamiz.
        if lead.status not in {s["key"] for s in stages_view}:
            stages_view.append({"key": lead.status, "label": lead.status, "color": "dim"})
        current_stage_color = next((s["color"] for s in stages_view if s["key"] == lead.status), "dim")
        notes_view = [{"text": n.text, "created_at": n.created_at, "manager": n.manager.full_name if n.manager else "?"} for n in notes]
    finally:
        session.close()
    return render_template(
        "lead_detail.html", lead=lead_view, notes=notes_view, custom_fields=custom_fields_view,
        stages=stages_view, current_stage_color=current_stage_color, sales=sales_view,
        now_date=dt.datetime.utcnow().date(), other_answers=other_answers,
    )


# ---------------------------------------------------------------------------
# Qayta aloqa (follow-up) -- "next_contact_at" belgilangan barcha lidlarni
# YAQINLASHGAN/O'TIB KETGAN tartibda ko'rsatadi, shu kunda yoki muddati
# o'tgan aloqalar ENG YUQORIDA turadi ("birinchi o'rinda"). Menejer o'ziga
# biriktirilganlarni, admin BARCHASINI ko'radi. Kunlik Telegram eslatmasi
# `scheduler.py`dagi `job_followup_reminders()` orqali (shu yerdagi
# `_due_followups_query()` bilan bir xil mantiqda) yuboriladi.
# ---------------------------------------------------------------------------

def _followups_due_count(session, manager_id: int | None = None) -> int:
    """Bugun yoki muddati o'tgan ("kechiktirilgan") qayta aloqalar soni --
    navbar'dagi belgi (badge) va Dashboard kartochkasi uchun. `manager_id`
    berilsa faqat shu menejerga biriktirilgan lidlar hisoblanadi."""
    today_end = dt.datetime.utcnow().replace(hour=23, minute=59, second=59, microsecond=0)
    q = session.query(Lead).filter(Lead.next_contact_at.isnot(None), Lead.next_contact_at <= today_end)
    if manager_id is not None:
        q = q.filter(Lead.assigned_manager_id == manager_id)
    return q.count()


# 2026-08, foydalanuvchi so'rovi: "bolimdan bolimga toishda sal qotvoti" --
# quyidagi context processor HAR BIR sahifa ochilganda (butun sayt bo'ylab)
# ishga tushadi va alohida DB sessiya ochib 1-2 so'rov yuboradi. Bu o'zi
# tezkor so'rovlar bo'lsa-da, foydalanuvchi bir necha bo'lim/tugmani ketma-ket
# bosganda har safar qo'shimcha DB borish-kelishi umumiy "sekinlik" hissini
# kuchaytiradi. Badge raqami soniyama-soniya aniq bo'lishi shart emas --
# shuning uchun `dashboard_data.get_kpis()`dagi bilan bir xil, foydalanuvchi
# bo'yicha QISQA MUDDATLI (TTL) keshni qo'llaymiz (bitta gunicorn worker
# bo'lgani uchun xavfsiz -- Dockerfile/render.yaml'da tasdiqlangan).
_FOLLOWUPS_BADGE_CACHE_TTL_SECONDS = 30
_followups_badge_cache: dict[str, tuple[float, int]] = {}
_followups_badge_cache_lock = threading.Lock()


def _price_uzs(price_usd) -> str:
    """Tarif narxining Payme AYNAN yechadigan so'm summasi ("254 000 so'm") --
    mijoz dollarda ko'rib, kartadan qancha so'm yechilishini bilmay qolmasin."""
    if not price_usd:
        return ""
    uzs = payme_subscribe.usd_to_tiyin(price_usd) // 100
    unit = {"ru": "сум", "en": "UZS"}.get(getattr(g, "lang", "uz"), "so'm")
    return f"{uzs:,}".replace(",", " ") + " " + unit


app.jinja_env.globals["price_uzs"] = _price_uzs


@app.context_processor
def _inject_followups_badge():
    """Har bir sahifada navbar'dagi "Qayta aloqa" havolasiga qizil raqamli
    belgi (badge) qo'shish uchun -- foydalanuvchi biror sahifani ochganda
    ham "bugun kimga qo'ng'iroq qilish kerak"ligi darhol ko'zga tashlanadi
    (alohida Qayta aloqa sahifasiga kirmasdan ham)."""
    if not (current_user.is_authenticated and permissions.has_module(current_user, "leads")):
        return {}

    cache_key = current_user.username
    now = time.monotonic()
    with _followups_badge_cache_lock:
        cached = _followups_badge_cache.get(cache_key)
    if cached and (now - cached[0]) < _FOLLOWUPS_BADGE_CACHE_TTL_SECONDS:
        return {"followups_due_count": cached[1]}

    session = get_session()
    try:
        manager_id = None
        if current_user.role != "admin":
            m = session.query(Manager).filter_by(username=current_user.username).first()
            manager_id = m.id if m else None
        count = _followups_due_count(session, manager_id)
        with _followups_badge_cache_lock:
            _followups_badge_cache[cache_key] = (now, count)
        return {"followups_due_count": count}
    except Exception:
        logger.exception("Qayta aloqa belgisini hisoblashda xatolik")
        return {}
    finally:
        session.close()


_IG_DM_BADGE_CACHE_TTL_SECONDS = 30
_ig_dm_badge_cache: dict[str, tuple[float, int]] = {}
_ig_dm_badge_cache_lock = threading.Lock()


@app.context_processor
def _inject_ig_dm_badge():
    """`base.html`dagi sidebar "Instagram xabarlar" bandiga javobsiz
    (is_unanswered) suhbatlar sonini qizil belgi sifatida qo'shadi --
    `_inject_followups_badge()` bilan bir xil qisqa muddatli (TTL) kesh
    naqshi (2026-09, "habarlani alohida panelga chiqaz side barga" so'rovi
    bilan birga qo'shildi)."""
    if not (current_user.is_authenticated and permissions.has_module(current_user, "target")):
        return {}

    cache_key = current_user.username
    now = time.monotonic()
    with _ig_dm_badge_cache_lock:
        cached = _ig_dm_badge_cache.get(cache_key)
    if cached and (now - cached[0]) < _IG_DM_BADGE_CACHE_TTL_SECONDS:
        return {"ig_dm_unanswered_count": cached[1]}

    session = get_session()
    try:
        count = session.query(IgDmConversation).filter_by(is_unanswered=True).count()
        with _ig_dm_badge_cache_lock:
            _ig_dm_badge_cache[cache_key] = (now, count)
        return {"ig_dm_unanswered_count": count}
    except Exception:
        logger.exception("Instagram xabarlar belgisini hisoblashda xatolik")
        return {}
    finally:
        session.close()


@app.context_processor
def _inject_plan_upsell():
    """`base.html`ga joriy kompaniyaning tarif ma'lumotini beradi:
      - `sidebar_plan`/`sidebar_plan_days_left`/`sidebar_plan_next` --
        sidebar pastidagi "tarifni oshirish" taklifi uchun (2026-09,
        foydalanuvchi so'rovi -- "Agent sam recommended tariff upgrade").
        Bularni FAQAT admin ko'radi -- menejer tarifni o'zgartira olmaydi.
      - `company_ai_enabled` -- ichki AI-yordamchi vidjetini ko'rsatish/
        yashirish uchun, HAR BIR (admin VA menejer) autentifikatsiyalangan
        foydalanuvchi uchun hisoblanadi, chunki AI-xarajat cheklovi
        (foydalanuvchi so'rovi: "без искусственного интеллекта и без
        каких-то трат") menejerlarga ham tegishli, faqat admin uchun emas."""
    if not current_user.is_authenticated:
        return {}
    company = _current_company()
    if company is None:
        return {"company_ai_enabled": True}
    plan_def = plans.get_plan(company.plan)
    # 2026-09, foydalanuvchi so'rovi ("audio tahlilini ochirib turish mumkin
    # bolsin"): tarif AI'ga ruxsat bergan bo'lsa ham, admin buni Sozlamalar
    # sahifasidan qo'lda o'chirib qo'ygan bo'lishi mumkin
    # (`Company.ai_features_disabled`) -- bu holda vidjet HAM yashiriladi.
    result = {"company_ai_enabled": plan_def.ai_enabled and not getattr(company, "ai_features_disabled", False)}
    if current_user.role == "admin":
        days_left = None
        if company.paid_until:
            # Yuqoriga yaxlitlanadi: 5 kunlik sinovda ro'yxatdan o'tgan zahoti
            # ILGARI "4 kun qoldi" chiqardi (.days pastga yaxlitlaydi).
            remaining_s = (company.paid_until - dt.datetime.utcnow()).total_seconds()
            days_left = max(0, math.ceil(remaining_s / 86400))
        result.update({
            "sidebar_plan": plan_def,
            "sidebar_plan_days_left": days_left,
            "sidebar_plan_next": plans.next_plan_up(company.plan),
            # 2026-09, foydalanuvchi so'rovi ("agar to'ldirilmagan bo'lsa...
            # yordamchi... o'zingiz biznesingiz haqida tanishtiring degan
            # narsa chiqqan"): AI-yordamchi vidjeti yonida proaktiv taklif
            # bubble'i -- FAQAT admin uchun (faqat admin to'ldira oladi) va
            # FAQAT biznes profili hali umuman bo'sh bo'lsa.
            "company_business_profile_nudge": not business_profile.is_profile_filled(company),
        })
    return result


@app.context_processor
def _inject_impersonation_banner():
    """`base.html`ga platforma egasi HOZIR biror mijoz-kompaniya nomidan
    ko'ryaptimi (impersonatsiya) degan ma'lumotni beradi -- doimiy banner
    va "chiqish" tugmasi shu orqali chiziladi (2026-09, "CEO dashboard +
    impersonatsiya" ishi)."""
    if not (current_user.is_authenticated and flask_session.get("impersonator_manager_id")):
        return {}
    company = _current_company()
    return {
        "impersonation_active": True,
        "impersonation_company_name": company.name if company is not None else "?",
    }


@app.route("/qayta-aloqa")
@login_required
@module_required("leads")
def followups_list():
    session = get_session()
    try:
        manager_row = None
        if current_user.role != "admin":
            manager_row = session.query(Manager).filter_by(username=current_user.username).first()

        q = session.query(Lead).filter(Lead.next_contact_at.isnot(None))
        if manager_row:
            q = q.filter(Lead.assigned_manager_id == manager_row.id)
        leads = q.order_by(Lead.next_contact_at.asc()).all()

        now = dt.datetime.utcnow()
        today_date = now.date()
        rows = []
        for l in leads:
            due_date = l.next_contact_at.date()
            days_diff = (due_date - today_date).days
            if days_diff < 0:
                urgency = "overdue"
            elif days_diff == 0:
                urgency = "today"
            else:
                urgency = "upcoming"
            rows.append({
                "id": l.id, "full_name": l.full_name, "phone": l.phone,
                "status": l.status, "assigned_manager": l.assigned_manager.full_name if l.assigned_manager else "—",
                "next_contact_at": l.next_contact_at, "next_contact_note": l.next_contact_note,
                "days_diff": days_diff, "urgency": urgency,
            })
        # Ichida ENG avval "overdue" (eng ko'p kechikkani tepada), keyin
        # "today", keyin "upcoming" (eng yaqini tepada) -- shunchaki sana
        # bo'yicha o'sish tartibi (asc) buni ALLAQACHON to'g'ri beradi,
        # chunki o'tib ketgan sanalar har doim eng kichik.
        overdue_count = sum(1 for r in rows if r["urgency"] == "overdue")
        today_count = sum(1 for r in rows if r["urgency"] == "today")
    finally:
        session.close()
    return render_template(
        "followups.html", rows=rows, overdue_count=overdue_count, today_count=today_count,
        is_admin=(current_user.role == "admin"),
    )


# ---------------------------------------------------------------------------
# Admin: menejerlar
# ---------------------------------------------------------------------------

def _managers_view(target_company_id, *, back_url=None, page_title=None):
    """`/managers` (o'z kompaniyasi) VA `/companies/<id>/managers` (platforma
    egasi -- BOSHQA kompaniya) ikkalasi ham shu funksiyadan foydalanadi.
    `db.scoped_as(target_company_id)` -- shu blok davomida tenant-filtrni
    ANIQ shu kompaniyaga o'rnatadi, `current_user`ning o'z company_id'sidan
    mustaqil (2026-09, foydalanuvchi so'rovi: "kompaniyaga kirganda manager
    qo'shib bo'lmayapti" -- Manager tenant-filtrga tushgandan keyin,
    platforma egasi `/managers`da ENDI faqat o'z kompaniyasini ko'rar edi,
    boshqa (masalan yangi yaratilgan) kompaniyaga esa hech qanday yo'l
    bilan menejer qo'sha olmas edi)."""
    session = get_session()
    show_new_manager_modal = False
    try:
        with db.scoped_as(target_company_id):
            if request.method == "POST":
                show_new_manager_modal = True  # xato bo'lsa modal ochiq qoladi (pastda muvaffaqiyatda False bo'ladi)
                username = request.form.get("username", "").strip()
                password = request.form.get("password", "")
                full_name = request.form.get("full_name", "").strip()
                role = request.form.get("role", "manager")
                phone_number = request.form.get("phone_number", "").strip()
                moizvonki_login = request.form.get("moizvonki_login", "").strip().lower()
                telegram_user_id = request.form.get("telegram_user_id", "").strip()
                hire_date_str = request.form.get("hire_date", "").strip()
                modules = request.form.getlist("allowed_modules")
                if username and password:
                    # `username` HALI ATAYLAB GLOBAL unique (kompaniyalar
                    # oralig'ida ham) -- login formasi kompaniya tanlashni talab
                    # qilmasligi uchun. Shuning uchun "band" tekshiruvi ham
                    # GLOBAL bo'lishi kerak (`db.unscoped()`), aks holda boshqa
                    # kompaniyada band bo'lgan username bu yerda "bo'sh" ko'rinib,
                    # keyin DB darajasidagi unique cheklovga urilib xom xato
                    # (IntegrityError) chiqarardi.
                    with db.unscoped():
                        username_taken = session.query(Manager).filter_by(username=username).first() is not None
                        target_company_row = session.get(Company, target_company_id)
                    manager_limit = plans.manager_limit_for_plan(target_company_row.plan if target_company_row else None)
                    current_manager_count = session.query(Manager).count()  # `scoped_as` blokida -- shu kompaniyaga filtrlangan
                    if username_taken:
                        flash("Bu username allaqachon mavjud.", "error")
                    elif manager_limit is not None and current_manager_count >= manager_limit:
                        # 2026-09, tariflar tizimi ("чтобы по компаниям тоже было
                        # заметно, в чём разница" -- foydalanuvchi so'rovi): har
                        # tarifda menejer/admin hisoblar soni CHEKLANGAN
                        # (`plans.py`) -- bu HAQIQIY (marketing sahifasidagina
                        # emas) farq. Limitga yetgan kompaniya yangi hisob
                        # qo'shishdan oldin tarifni oshirishi kerak.
                        plan_name = plans.get_plan(target_company_row.plan if target_company_row else None).name
                        flash(
                            f"\"{plan_name}\" tarifida {manager_limit} tagacha hisob ruxsat etilgan -- "
                            f"limitga yetdingiz. Ko'proq hisob uchun tarifni yangilang.", "error",
                        )
                    else:
                        m = Manager(username=username, full_name=full_name, role=role, company_id=target_company_id)
                        m.set_password(password)
                        m.phone_number = phone_number or None
                        m.moizvonki_login = moizvonki_login or None
                        m.telegram_user_id = telegram_user_id or None
                        if hire_date_str:
                            try:
                                m.hire_date = dt.datetime.strptime(hire_date_str, "%Y-%m-%d")
                            except ValueError:
                                pass
                        m.allowed_modules = permissions.serialize_allowed_modules(modules)
                        session.add(m)
                        session.commit()
                        flash(f"{username} qo'shildi.", "success")
                        show_new_manager_modal = False
            all_managers = session.query(Manager).order_by(Manager.created_at).all()
            rows = [{"id": m.id, "username": m.username, "full_name": m.full_name, "role": m.role, "is_active": m.is_active, "phone_number": m.phone_number, "moizvonki_login": m.moizvonki_login, "telegram_user_id": m.telegram_user_id, "hire_date": m.hire_date} for m in all_managers]
    finally:
        session.close()
    return render_template(
        "managers.html", managers=rows, modules=permissions.MODULES,
        default_modules=permissions.DEFAULT_MANAGER_MODULES, show_new_manager_modal=show_new_manager_modal,
        back_url=back_url, page_title=page_title,
    )


@app.route("/menejer-faoliyati")
@login_required
@module_required("leads")
@admin_required
def manager_daily_activity():
    """2026-09, foydalanuvchi so'rovi ("bitta menejer nechta odam bilan
    kuniga lead bilan gaplashyapti, kvalifikatsiya nechta odam bilan
    qilyapti... to'liq ma'lumot"): kunlik (standart -- bugun, `?date=`
    bilan boshqa kun) menejer bo'yicha faollik hisoboti --
    `manager_reporting.daily_manager_activity()`ga qarang."""
    date_raw = request.args.get("date", "").strip()
    try:
        day = dt.datetime.strptime(date_raw, "%Y-%m-%d").date() if date_raw else tz_utils.today_local()
    except ValueError:
        day = tz_utils.today_local()
        flash("Sana noto'g'ri formatda -- bugungi kun ko'rsatilmoqda.", "error")
    session = get_session()
    try:
        rows = manager_reporting.daily_manager_activity(session, current_user.company_id, day=day)
    finally:
        session.close()
    return render_template(
        "manager_daily_activity.html", rows=rows, selected_date=day.isoformat(),
        today=tz_utils.today_local().isoformat(),
        yesterday=(tz_utils.today_local() - dt.timedelta(days=1)).isoformat(),
    )


@app.route("/managers", methods=["GET", "POST"])
@login_required
@admin_required
def managers():
    return _managers_view(current_user.company_id)


# MUHIM: `company_managers()`ning tanasi shu yerda EMAS -- u
# `platform_owner_required` ta'riflangandan KEYIN, pastda ("Kompaniyalar"
# bo'limi yonida) joylashtirilgan, chunki dekoratorlar MODUL YUKLANGANDA
# (import vaqtida) chaqiriladi, `platform_owner_required` esa hali shu
# nuqtada ta'riflanmagan bo'lardi (NameError).


@app.route("/managers/<int:manager_id>/edit", methods=["GET", "POST"])
@login_required
@admin_required
def manager_edit(manager_id):
    session = get_session()
    try:
        # 2026-09, foydalanuvchi so'rovi ("kompaniyaga kirganda manager
        # qo'shib bo'lmayapti"): platforma egasi endi `/companies/<id>/managers`
        # orqali BOSHQA kompaniyaning menejerini ham qo'sha oladi -- shuning
        # uchun bu yerda ham uni TAHRIRLASH imkoni bo'lishi kerak, garchi u
        # egasining O'Z kompaniyasida bo'lmasa ham. Avval GLOBAL (unscoped)
        # qidiramiz -- topilsa, QOLGAN butun view o'sha menejerning O'Z
        # kompaniyasi konteksti bilan ishlaydi (db.scoped_as).
        with db.unscoped():
            m = session.get(Manager, manager_id)
        if not m:
            flash("Menejer topilmadi.", "error")
            return redirect(url_for("managers"))

        same_company = m.company_id == getattr(current_user, "company_id", None)
        if not same_company and not _is_platform_owner():
            # Oddiy (platforma egasi bo'lmagan) admin boshqa kompaniyaning
            # menejerini tahrirlay olmasligi kerak.
            flash("Menejer topilmadi.", "error")
            return redirect(url_for("managers"))
        redirect_target = (
            url_for("managers") if same_company else url_for("company_managers", company_id=m.company_id)
        )

        # `db.scoped_as(m.company_id)` -- oddiy holatda bu allaqachon joriy
        # foydalanuvchining o'z kompaniyasi bilan bir xil (zararsiz), lekin
        # platforma egasi BOSHQA kompaniyaning menejerini tahrirlayotganda
        # aynan shu menejerning O'Z kompaniyasi konteksti bilan ishlash
        # kerak (masalan "yagona faol admin" tekshiruvi shu kompaniya
        # doirasida bo'lishi kerak, egasining o'zi doirasida emas).
        with db.scoped_as(m.company_id):
            return _manager_edit_body(session, m, redirect_target)
    finally:
        session.close()


def _manager_edit_body(session, m, redirect_target):
    if request.method == "POST":
        new_username = request.form.get("username", "").strip()
        new_full_name = request.form.get("full_name", "").strip()
        new_role = request.form.get("role", "manager")
        new_password = request.form.get("password", "")
        new_phone = request.form.get("phone_number", "").strip()
        new_moizvonki_login = request.form.get("moizvonki_login", "").strip().lower()
        new_telegram_user_id = request.form.get("telegram_user_id", "").strip()
        new_hire_date_str = request.form.get("hire_date", "").strip()
        new_modules = request.form.getlist("allowed_modules")
        is_active = request.form.get("is_active") == "on"

        # `username` global unique -- shuning uchun "band" tekshiruvi ham
        # `db.unscoped()` bilan GLOBAL bo'lishi kerak (managers() dagi
        # izohga qarang).
        with db.unscoped():
            username_conflict = session.query(Manager).filter(
                Manager.username == new_username, Manager.id != m.id
            ).first() is not None

        if not new_username:
            flash("Username bo'sh bo'lishi mumkin emas.", "error")
        elif username_conflict:
            flash("Bu username boshqa hisobda band.", "error")
        else:
            # O'zining yagona admin hisobini nofaol qilib qo'yishning oldini
            # olamiz -- aks holda hech kim tizimga kira olmay qoladigan
            # holatga tushib qolishi mumkin.
            if not is_active and m.role == "admin":
                other_active_admins = session.query(Manager).filter(
                    Manager.role == "admin", Manager.is_active == True, Manager.id != m.id  # noqa: E712
                ).count()
                if other_active_admins == 0:
                    flash("Bu yagona faol admin -- uni nofaol qilib bo'lmaydi.", "error")
                    return render_template("manager_edit.html", m={
                        "id": m.id, "username": m.username, "full_name": m.full_name,
                        "role": m.role, "is_active": m.is_active, "phone_number": m.phone_number,
                        "moizvonki_login": m.moizvonki_login, "telegram_user_id": m.telegram_user_id, "hire_date": m.hire_date,
                        "allowed_modules": permissions.parse_allowed_modules(m.allowed_modules),
                    }, modules=permissions.MODULES)

            m.username = new_username
            m.full_name = new_full_name or None
            m.role = new_role
            m.is_active = is_active
            m.phone_number = new_phone or None
            m.moizvonki_login = new_moizvonki_login or None
            m.telegram_user_id = new_telegram_user_id or None
            if new_hire_date_str:
                try:
                    m.hire_date = dt.datetime.strptime(new_hire_date_str, "%Y-%m-%d")
                except ValueError:
                    pass
            else:
                m.hire_date = None
            m.allowed_modules = permissions.serialize_allowed_modules(new_modules)
            if new_password:
                m.set_password(new_password)
            session.commit()
            flash(f"{new_username} yangilandi.", "success")
            return redirect(redirect_target)

    m_view = {
        "id": m.id, "username": m.username, "full_name": m.full_name, "role": m.role, "is_active": m.is_active,
        "phone_number": m.phone_number, "moizvonki_login": m.moizvonki_login, "telegram_user_id": m.telegram_user_id, "hire_date": m.hire_date,
        "allowed_modules": permissions.parse_allowed_modules(m.allowed_modules),
    }
    return render_template("manager_edit.html", m=m_view, modules=permissions.MODULES)


# ---------------------------------------------------------------------------
# Kompaniyalar (multi-tenant, item 5 + obuna/to'lov, 2026-08 foydalanuvchi
# so'rovi: "hammasini akkauntlani tarif asosida ishlidigan qilib ber
# tolovsiz ishlamasin"). BU SAHIFA FAQAT PLATFORMA EGASI uchun -- ya'ni
# "Company #1" (`ensure_default_company()` yaratgan, sizning o'z
# biznesingiz) admin(lar)i uchun. Har bir mijoz-kompaniyaning o'z admini
# BU SAHIFANI KO'RMASLIGI kerak (aks holda boshqa kompaniyalarning
# to'lov holatini ko'rib/o'zgartirib qo'yishi mumkin edi).
#
# MUHIM (ATAYLAB SODDALASHTIRISH, hozircha): "platforma egasi" ekanini
# aniqlash uchun ALOHIDA maydon/rol hali yo'q -- shunchaki "company_id == 1"
# ekanini tekshiramiz (bitta kompaniya bo'lgan hozirgi bosqichda bu har
# doim to'g'ri). Item 5'ning keyingi bosqichida (ro'yxatdan o'tish orqali
# HAQIQIY 2-3-4-... kompaniya paydo bo'lganda) buni aniq `is_platform_owner`
# bayrog'iga almashtirish kerak -- hozirgi "id==1" konventsiyasi ishlaydi,
# lekin keyinchalik xatoga moyil (masalan kimdir Company #1'ni o'chirib,
# qayta yaratsa, yangi ID 1 bo'lmasligi mumkin).
# ---------------------------------------------------------------------------

def _is_platform_owner() -> bool:
    return current_user.is_authenticated and current_user.role == "admin" and getattr(current_user, "company_id", None) == db.get_default_company_id()


def platform_owner_required(fn):
    from functools import wraps

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not _is_platform_owner():
            flash("Bu sahifa faqat platforma egasi uchun.", "error")
            return redirect(url_for("dashboard"))
        return fn(*args, **kwargs)

    return wrapper


def _generate_company_admin_username(session, company_name: str, company_id: int) -> str:
    """Yangi kompaniya uchun avtomatik admin username tanlaydi.

    `Manager.username` ATAYLAB global unique (login sahifasi kompaniya
    tanlashni talab qilmasligi uchun) -- shuning uchun bandlikni ham
    `db.unscoped()` bilan GLOBAL tekshiramiz."""
    base = re.sub(r"[^a-z0-9]+", "", company_name.lower())[:20] or "company"
    candidate = f"{base}_admin"
    with db.unscoped():
        taken = session.query(Manager).filter_by(username=candidate).first() is not None
    if not taken:
        return candidate
    # Nom asosidagi variant band bo'lsa -- kompaniya ID'si bilan kafolatlangan
    # noyob variant (ID takrorlanmasligi sababli bu doim bo'sh bo'ladi).
    return f"{base}{company_id}_admin"


@app.route("/companies", methods=["GET", "POST"])
@login_required
@platform_owner_required
def companies():
    session = get_session()
    show_new_company_modal = False
    try:
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip() or None
            plan = request.form.get("plan", "trial")
            if not name:
                flash("Kompaniya nomi bo'sh bo'lishi mumkin emas.", "error")
                show_new_company_modal = True
            elif email and session.query(Company).filter_by(email=email).first():
                flash("Bu email allaqachon boshqa kompaniyada ishlatilgan.", "error")
                show_new_company_modal = True
            else:
                c = Company(name=name, email=email, plan=plan, is_active=True)
                # 2026-09 TUZATISH: ilgari bu yer TANLANGAN tarifdan qat'iy
                # nazar HAR DOIM 14 kunga qattiq yozilgan edi (hatto pullik
                # tarif tanlansa ham) -- endi xuddi ochiq ro'yxatdan o'tish
                # (`/signup`) bilan BIR XIL qoida: "sinov" tanlansa
                # `plans.py`dagi muddat (2026-09dan -- 7 kun), pullik tarif
                # tanlansa qisqa to'lov-muhlati (`_SIGNUP_GRACE_DAYS`).
                plan_def_new = plans.get_plan(plan)
                c.paid_until = dt.datetime.utcnow() + dt.timedelta(
                    days=plan_def_new.period_days if plan_def_new.period_days else _SIGNUP_GRACE_DAYS
                )
                session.add(c)
                session.commit()

                # 2026-09, foydalanuvchi so'rovi ("kompaniya yaratgandan
                # keyin unga admin ham yaratilsin, srazu u ozi
                # managerlarini ochvoladi"): yangi kompaniya DARHOL o'zi
                # kira oladigan admin hisobi va standart voronka
                # bosqichlari bilan boshlanadi -- aks holda platforma
                # egasi har safar qo'lda Manager yaratishi kerak bo'lardi.
                admin_username = _generate_company_admin_username(session, name, c.id)
                admin_password = secrets.token_urlsafe(6)
                admin = Manager(
                    username=admin_username, role="admin", company_id=c.id,
                    full_name=f"{name} -- admin",
                )
                admin.set_password(admin_password)
                session.add(admin)
                session.commit()
                db.seed_default_funnel_stages_for_company(c.id)

                _new_company_period_days = plan_def_new.period_days if plan_def_new.period_days else _SIGNUP_GRACE_DAYS
                _new_company_period_label = "sinov" if plan_def_new.period_days else "to'lov muhlati"
                flash(
                    f"'{name}' kompaniyasi qo'shildi ({_new_company_period_days} "
                    f"kunlik {_new_company_period_label} bilan). "
                    f"Uning admin kirish ma'lumotlari -- login: \"{admin_username}\", "
                    f"parol: \"{admin_password}\". Buni albatta mijozga yetkazing -- "
                    f"parol qayta ko'rsatilmaydi!",
                    "success",
                )
        all_companies = session.query(Company).order_by(Company.created_at.desc()).all()
        now = dt.datetime.utcnow()
        rows = []
        for c in all_companies:
            with db.scoped_as(c.id):
                manager_count = session.query(Manager).count()
                first_admin = (
                    session.query(Manager)
                    .filter_by(role="admin")
                    .order_by(Manager.created_at.asc())
                    .first()
                )
            rows.append({
                "id": c.id, "name": c.name, "email": c.email, "plan": c.plan,
                "plan_name": plans.get_plan(c.plan).name,
                "is_active": c.is_active, "paid_until": c.paid_until,
                "is_paid_up": c.is_paid_up(now), "created_at": c.created_at,
                # 2026-09, foydalanuvchi so'rovi ("Админу должно видеться всё,
                # какие компании создаются, кто зарегистрировался"): mijoz
                # o'zi ochiq `/signup` orqali ro'yxatdan o'tganmi, yoki
                # platforma egasi qo'lda yaratganmi -- va shu kompaniyaning
                # BIRINCHI admin login'i (kim ro'yxatdan o'tgani darhol
                # ko'rinishi uchun).
                "source": c.source or "admin",
                "manager_count": manager_count,
                "first_admin_username": first_admin.username if first_admin else None,
                "is_new": (now - c.created_at).total_seconds() < 86400 if c.created_at else False,
            })
    finally:
        session.close()
    return render_template("companies.html", companies=rows, show_new_company_modal=show_new_company_modal)


# ---------------------------------------------------------------------------
# Impersonatsiya (item C, foydalanuvchi so'rovi: "CEO dashboard +
# impersonatsiya" -- to'liq kirish tanlandi): platforma egasi biror
# mijoz-kompaniyaning DASHBOARD'ini xuddi o'sha kompaniyaning admini kabi
# ko'rishi/boshqarishi kerak (qo'llab-quvvatlash uchun). Eng ishonchli
# yo'l -- `current_user`ning O'ZINI vaqtincha o'sha kompaniyaning admin
# `Manager`iga almashtirish (`login_user`): shunda kod bazasidagi BARCHA
# joy (`current_user.company_id`ga tayanadigan `_current_company()`,
# tenant-scope, modul/tarif tekshiruvlari, KPI/CRM sahifalari) HECH
# QANDAY maxsus holatga muhtoj bo'lmasdan, allaqachon TO'G'RI ishlaydi.
# Asl (platforma egasi) identifikatorini yo'qotib qo'ymaslik uchun uning
# `manager_id`si Flask sessiyasida (`impersonator_manager_id`) saqlanadi
# -- shundan "chiqish" tugmasi qaytib chiqadi, va HAR bir seans
# `ImpersonationLog`ga (audit) yoziladi.
# ---------------------------------------------------------------------------

def _end_impersonation_if_any(reason: str) -> None:
    """Impersonatsiya tugaganda (chiqish tugmasi yoki oddiy `/logout`)
    audit-yozuvni yopadi va sessiya bayroqlarini tozalaydi. Bayroq yo'q
    bo'lsa (impersonatsiya qilinmagan) -- jim o'tkaziladi."""
    log_id = flask_session.pop("impersonation_log_id", None)
    flask_session.pop("impersonator_manager_id", None)
    if log_id is None:
        return
    session = get_session()
    try:
        with db.unscoped():
            log_row = session.get(ImpersonationLog, log_id)
            if log_row is not None and log_row.ended_at is None:
                log_row.ended_at = dt.datetime.utcnow()
                log_row.ended_reason = reason
                session.commit()
    except Exception:
        logger.exception("Impersonatsiya audit-yozuvini yopishda xatolik (log_id=%s)", log_id)
    finally:
        session.close()


@app.route("/companies/<int:company_id>/impersonate", methods=["POST"])
@login_required
@platform_owner_required
def company_impersonate(company_id):
    if flask_session.get("impersonator_manager_id"):
        flash("Avval joriy impersonatsiyadan chiqing.", "error")
        return redirect(url_for("companies"))
    if company_id == getattr(current_user, "company_id", None):
        flash("O'z kompaniyangiz nomidan impersonatsiya qilib bo'lmaydi.", "error")
        return redirect(url_for("companies"))

    owner_manager_id = int(current_user.id)
    owner_username = current_user.username

    session = get_session()
    try:
        with db.unscoped():
            company = session.get(Company, company_id)
        if company is None:
            flash(lang_module.translate("common.company_not_found", g.lang), "error")
            return redirect(url_for("companies"))
        company_name = company.name

        with db.scoped_as(company_id):
            target = (
                session.query(Manager)
                .filter_by(role="admin", is_active=True)
                .order_by(Manager.created_at.asc())
                .first()
            )
        if target is None:
            flash(f"\"{company_name}\" kompaniyasida faol admin hisob topilmadi -- impersonatsiya qilib bo'lmaydi.", "error")
            return redirect(url_for("companies"))
        target_id = target.id
        target_user = ManagerUser(target)

        log_row = ImpersonationLog(
            owner_manager_id=owner_manager_id, owner_username=owner_username,
            target_company_id=company_id, target_company_name=company_name,
            target_manager_id=target_id,
        )
        session.add(log_row)
        session.commit()
        log_id = log_row.id
    finally:
        session.close()

    logger.warning(
        "IMPERSONATSIYA BOSHLANDI: %s (manager_id=%s) -> \"%s\" (company_id=%s, target_manager_id=%s)",
        owner_username, owner_manager_id, company_name, company_id, target_id,
    )
    login_user(target_user)
    flask_session["impersonator_manager_id"] = owner_manager_id
    flask_session["impersonation_log_id"] = log_id
    flash(f"Endi \"{company_name}\" nomidan ko'ryapsiz.", "success")
    return redirect(url_for("dashboard"))


@app.route("/impersonate/exit", methods=["POST"])
@login_required
def impersonate_exit():
    owner_manager_id = flask_session.get("impersonator_manager_id")
    if not owner_manager_id:
        flash("Impersonatsiya seansi topilmadi.", "error")
        return redirect(url_for("dashboard"))

    session = get_session()
    try:
        with db.unscoped():
            owner = session.get(Manager, int(owner_manager_id))
        if owner is None or not owner.is_active:
            _end_impersonation_if_any("exit")
            flash("Asl hisobingiz topilmadi -- qaytadan kiring.", "error")
            return redirect(url_for("logout"))
        owner_user = ManagerUser(owner)
    finally:
        session.close()

    _end_impersonation_if_any("exit")
    login_user(owner_user)
    flash("Impersonatsiyadan chiqdingiz.", "success")
    return redirect(url_for("companies"))


@app.route("/companies/murojaatlar")
@login_required
@platform_owner_required
def landing_contact_submissions_view():
    """2026-09, foydalanuvchi so'rovi ("hamasini odmalar nimani
    soravtkaniyam korinsin" -- landing (replix.uz) "Biz bilan bog'laning"
    formasi orqali kelgan murojaatlar): ILGARI bu murojaatlar FAQAT
    `kv_store`da (yoki ENV sozlangan bo'lsagina Telegram'da) ko'rinardi --
    admin uchun HECH QANDAY sahifa yo'q edi. Bu FAQAT platforma egasiga
    tegishli (Replix'ning O'ZINI sotib olmoqchi bo'lgan odamlarning
    murojaati -- biror mijoz-kompaniyaning CRM lidi EMAS), shuning uchun
    `@platform_owner_required` bilan qattiq cheklangan."""
    submissions = kv_store.get_json("landing_contact_submissions", default=[])
    if not isinstance(submissions, list):
        submissions = []
    rows = list(reversed(submissions[-200:]))
    for row in rows:
        row["created_dt"] = None
        try:
            row["created_dt"] = dt.datetime.fromisoformat(row.get("created_at", ""))
        except (TypeError, ValueError):
            pass
    return render_template("landing_contact_submissions.html", submissions=rows)


@app.route("/companies/ai-suhbatlar")
@login_required
@platform_owner_required
def ai_conversations_view():
    """2026-09, "superadmin AI-suhbatlar paneli" so'rovi: platforma egasi
    BUTUN PLATFORMA bo'yicha AI-yordamchi (web vidjet + Telegram bot)
    suhbatlarini -- va ular ichida AI javob TOPOLMAGAN savollarni (javob-
    relesi bilan birga) -- BITTA sahifada ko'radi. Faqat O'QISH uchun
    (hech narsa o'zgartirmaydi, javob berish Telegram orqali -- yuqoridagi
    `_try_handle_assistant_reply()`ga qarang).

    Web/Telegram suhbat tarixi `kv_store` (`KVEntry`)da saqlanadi --
    kalitlar orqali (`web_chat_history:<manager_id>` / `conv:<chat_id>`)
    LIKE bilan qidiriladi. `KVEntry`ning o'zi tenant-filtriga TUSHMAYDI
    (`_COMPANY_SCOPED_MODELS`da yo'q), lekin undan topilgan `manager_id`
    orqali `Manager`ni (tenant-filtrga tushadi) qidirishda `db.unscoped()`
    SHART -- aks holda faqat platforma egasining O'Z kompaniyasidagi
    menejerlar topiladi, boshqa mijoz-kompaniyalarniki "orfan" bo'lib
    ko'rinib qoladi."""
    session = get_session()
    try:
        # 1) Web suhbatlar -- 'web_chat_history:<manager_id>'
        web_rows = session.query(KVEntry).filter(KVEntry.key.like("web_chat_history:%")).all()
        web_conversations = []
        for kv in web_rows:
            try:
                manager_id = int(kv.key.split(":", 1)[1])
            except (IndexError, ValueError):
                continue
            try:
                history = json.loads(kv.value)
            except (TypeError, ValueError):
                history = []
            if not isinstance(history, list):
                history = []
            with db.unscoped():
                manager = session.get(Manager, manager_id)
                company = session.get(Company, manager.company_id) if manager and manager.company_id else None
            web_conversations.append({
                "manager_id": manager_id,
                "manager_name": (manager.full_name or manager.username) if manager else None,
                "company_name": company.name if company else None,
                "orphaned": manager is None,
                "message_count": len(history),
                "updated_at": kv.updated_at,
            })
        web_conversations.sort(key=lambda r: r["updated_at"] or dt.datetime.min, reverse=True)

        # 2) Telegram suhbatlar -- 'conv:<chat_id>'
        tg_rows = session.query(KVEntry).filter(KVEntry.key.like("conv:%")).all()
        tg_conversations = []
        for kv in tg_rows:
            chat_id_str = kv.key.split(":", 1)[1]
            try:
                history = json.loads(kv.value)
            except (TypeError, ValueError):
                history = []
            if not isinstance(history, list):
                history = []
            with db.unscoped():
                manager = session.query(Manager).filter_by(telegram_user_id=chat_id_str).first()
                mgr_company = session.get(Company, manager.company_id) if manager and manager.company_id else None
            group_company = session.query(Company).filter_by(telegram_group_id=chat_id_str).first()
            if manager is not None:
                label = f"{manager.full_name or manager.username} ({mgr_company.name if mgr_company else 'kompaniyasiz'})"
            elif group_company is not None:
                label = f"{group_company.name} (guruh)"
            else:
                label = f"Noma'lum chat (ID: {chat_id_str})"
            tg_conversations.append({
                "chat_id": chat_id_str,
                "label": label,
                "message_count": len(history),
                "updated_at": kv.updated_at,
            })
        tg_conversations.sort(key=lambda r: r["updated_at"] or dt.datetime.min, reverse=True)

        # 3) Javobsiz savollar -- BARCHA kompaniyalar (tenant-filtr o'chirilgan)
        with db.unscoped():
            unanswered_rows = (
                session.query(AssistantUnanswered)
                .order_by(AssistantUnanswered.is_resolved.asc(), AssistantUnanswered.created_at.desc())
                .limit(200)
                .all()
            )
            unanswered = []
            for u in unanswered_rows:
                company = session.get(Company, u.company_id) if u.company_id else None
                unanswered.append({
                    "id": u.id, "question": u.question,
                    "manager_name": u.manager_name or "—",
                    "company_name": company.name if company else "—",
                    "origin": u.origin, "created_at": u.created_at,
                    "answered_at": u.answered_at, "answered_by": u.answered_by,
                    "answer_text": u.answer_text,
                })

        # Drill-in: bitta manager (web) yoki bitta chat (Telegram) transkripti
        transcript = None
        transcript_kind = None
        transcript_title = None
        manager_id_param = request.args.get("manager_id", type=int)
        chat_id_param = request.args.get("chat_id", type=str)
        if manager_id_param:
            history = kv_store.get_json(f"web_chat_history:{manager_id_param}", default=[])
            transcript = history if isinstance(history, list) else []
            transcript_kind = "web"
            with db.unscoped():
                manager = session.get(Manager, manager_id_param)
            transcript_title = (manager.full_name or manager.username) if manager else f"Manager #{manager_id_param} (o'chirilgan)"
        elif chat_id_param:
            history = kv_store.get_json(f"conv:{chat_id_param}", default=[])
            transcript = history if isinstance(history, list) else []
            transcript_kind = "telegram"
            transcript_title = f"Telegram chat ID: {chat_id_param}"

        return render_template(
            "ai_conversations.html",
            web_conversations=web_conversations,
            tg_conversations=tg_conversations,
            unanswered=unanswered,
            transcript=transcript,
            transcript_kind=transcript_kind,
            transcript_title=transcript_title,
        )
    finally:
        session.close()


@app.route("/companies/<int:company_id>/edit", methods=["GET", "POST"])
@login_required
@platform_owner_required
def company_edit(company_id):
    session = get_session()
    try:
        c = session.get(Company, company_id)
        if not c:
            flash(lang_module.translate("common.company_not_found", g.lang), "error")
            return redirect(url_for("companies"))

        if request.method == "POST":
            action = request.form.get("action", "save")
            if action == "extend_30":
                # Tez-tez ishlatiladigan amal: to'lov kelganda 30 kunga
                # uzaytirish -- joriy `paid_until`dan (agar hali o'tmagan
                # bo'lsa) yoki bugundan (agar allaqachon tugagan bo'lsa)
                # hisoblanadi, shunda ketma-ket to'lovlar bir-birining
                # ustiga to'g'ri qo'shiladi.
                base = c.paid_until if (c.paid_until and c.paid_until > dt.datetime.utcnow()) else dt.datetime.utcnow()
                c.paid_until = base + dt.timedelta(days=30)
                c.is_active = True
                session.commit()
                flash(f"'{c.name}' uchun 30 kunga uzaytirildi (yangi muddat: {c.paid_until.strftime('%Y-%m-%d')}).", "success")
            elif action == "suspend":
                c.is_active = False
                session.commit()
                flash(f"'{c.name}' hisobi to'xtatildi -- endi kirish yopiq.", "success")
            elif action == "remove_limit":
                c.paid_until = None
                c.is_active = True
                session.commit()
                flash(lang_module.translate("company_edit.unlimited_flash", g.lang, name=c.name), "success")
            else:
                c.name = request.form.get("name", c.name).strip() or c.name
                c.email = request.form.get("email", "").strip() or None
                c.plan = request.form.get("plan", c.plan)
                c.is_active = request.form.get("is_active") == "on"
                paid_until_str = request.form.get("paid_until", "").strip()
                if paid_until_str:
                    try:
                        c.paid_until = dt.datetime.strptime(paid_until_str, "%Y-%m-%d")
                    except ValueError:
                        flash(lang_module.translate("company_edit.bad_date_flash", g.lang), "error")
                        session.rollback()
                        return redirect(url_for("company_edit", company_id=company_id))
                else:
                    c.paid_until = None
                session.commit()
                flash(lang_module.translate("company_edit.updated_flash", g.lang, name=c.name), "success")
            return redirect(url_for("companies"))

        c_view = {
            "id": c.id, "name": c.name, "email": c.email, "plan": c.plan,
            "is_active": c.is_active, "paid_until": c.paid_until,
            "is_paid_up": c.is_paid_up(),
        }
    finally:
        session.close()
    return render_template("company_edit.html", c=c_view, plan_list=plans.PLAN_LIST)


@app.route("/companies/<int:company_id>/toggle-active", methods=["POST"])
@login_required
@platform_owner_required
def company_toggle_active(company_id):
    """2026-09, foydalanuvchi so'rovi ("kompanyalar bo'limida o'chirishni
    yoq/o'chirib tashash mumkin bo'lsin"): kompaniyalar RO'YXATIDAN
    (`company_edit.html` ichiga kirmasdan) BITTA bosish bilan
    faollashtirish/to'xtatish -- bu mantiqning o'zi (`Company.is_active`)
    ilgari HAM bor edi (`company_edit`dagi "Hisobni to'xtatish" tugmasi
    orqali), lekin ro'yxat sahifasida hech qanday tezkor tugma yo'q edi --
    har safar "Tahrirlash"ga kirib, pastga aylanib, tugmani topish kerak
    edi. `Company.is_active=False` bo'lsa -- shu kompaniyaning HAMMA
    foydalanuvchisi (login funksiyasi orqali) tizimga kira olmay qoladi,
    lekin ma'lumotlari (leadlar, sozlamalar) o'chirilmaydi -- xohlagan
    payt qaytadan yoqish mumkin."""
    if company_id == 1:
        flash("Asosiy (o'zingizning) kompaniyani bu yerdan o'chirib bo'lmaydi.", "error")
        return redirect(url_for("companies"))
    session = get_session()
    try:
        c = session.get(Company, company_id)
        if not c:
            flash(lang_module.translate("common.company_not_found", g.lang), "error")
            return redirect(url_for("companies"))
        c.is_active = not c.is_active
        session.commit()
        if c.is_active:
            flash(f"'{c.name}' qayta faollashtirildi.", "success")
        else:
            flash(f"'{c.name}' to'xtatildi -- endi bu kompaniyaning hech kim tizimga kira olmaydi.", "success")
    finally:
        session.close()
    return redirect(url_for("companies"))


@app.route("/companies/<int:company_id>/delete", methods=["POST"])
@login_required
@platform_owner_required
def company_delete(company_id):
    """2026-09, foydalanuvchi so'rovi: "kompaniyalarni o'chirib tashlash
    chiqar" -- `company_toggle_active`dan (faqat kirishni yopadi, ma'lumot
    qoladi) FARQLI o'laroq, bu QAYTARIB BO'LMAYDIGAN o'chirish: kompaniyaning
    O'ZI va unga tegishli BARCHA ma'lumot (menejerlar, leadlar, qo'ng'iroqlar,
    SMM, IG DM va h.k. -- `db.delete_company_cascade()`ga qarang) butunlay
    o'chiriladi. Xato bilan bosilib ketmasligi uchun admin kompaniya NOMINI
    aniq (harfma-harf) kiritishi shart (`companies.html`dagi modal)."""
    if company_id == 1:
        flash("Asosiy (o'zingizning) kompaniyani o'chirib bo'lmaydi.", "error")
        return redirect(url_for("companies"))
    session = get_session()
    try:
        c = session.get(Company, company_id)
        if not c:
            flash(lang_module.translate("common.company_not_found", g.lang), "error")
            return redirect(url_for("companies"))
        confirm_name = request.form.get("confirm_name", "").strip()
        if confirm_name != c.name:
            flash(f"O'chirish bekor qilindi -- kiritilgan nom kompaniya nomiga ('{c.name}') to'liq mos kelmadi.", "error")
            return redirect(url_for("companies"))
        name = c.name
        counts = db.delete_company_cascade(session, company_id)
        session.commit()
        total_rows = sum(counts.values())
        flash(f"'{name}' kompaniyasi va unga tegishli {total_rows} ta yozuv butunlay o'chirildi.", "success")
    except Exception:
        session.rollback()
        logger.exception("Kompaniyani o'chirishda xatolik (company_id=%s)", company_id)
        flash("O'chirishda kutilmagan xatolik yuz berdi -- hech narsa o'zgartirilmadi.", "error")
    finally:
        session.close()
    return redirect(url_for("companies"))


@app.route("/companies/<int:company_id>/lead-forms")
@login_required
@platform_owner_required
def company_lead_forms(company_id):
    """2026-09, foydalanuvchi so'rovi ("kompaniyalarni tanlab, forma bo'yicha
    galochka qo'yib CRM ko'rish"): `/companies` sahifasidagi "CRM ko'rish"
    modali shu JSON'ni chaqirib, o'sha ANIQ kompaniyaning qaysi Meta
    Instant Formalaridan lead kelganini (va nechtadan) ko'rsatadi --
    modal ochilganda "dangasa" yuklanadi (har bir kompaniya qatori uchun
    oldindan so'ralmaydi, faqat tugma bosilganda)."""
    session = get_session()
    try:
        with db.scoped_as(company_id):
            rows = (
                session.query(Lead.form_id, Lead.form_name, func.count(Lead.id))
                .filter(Lead.form_id.isnot(None))
                .group_by(Lead.form_id, Lead.form_name)
                .order_by(func.count(Lead.id).desc())
                .all()
            )
            total_leads = session.query(func.count(Lead.id)).scalar() or 0
    finally:
        session.close()
    return jsonify({
        "forms": [{"id": fid, "name": fname or fid, "count": cnt} for fid, fname, cnt in rows],
        "total_leads": total_leads,
    })


@app.route("/companies/<int:company_id>/managers", methods=["GET", "POST"])
@login_required
@platform_owner_required
def company_managers(company_id):
    # 2026-09, foydalanuvchi so'rovi ("kompaniyaga kirganda manager qo'shib
    # bo'lmayapti"): platforma egasi endi bu sahifa orqali TO'G'RIDAN-TO'G'RI
    # (chiqib-kirmasdan) istalgan kompaniyaning menejerlarini
    # ko'rishi/qo'shishi mumkin -- ilgari buning YAGONA yo'li o'sha
    # kompaniyaning avtomatik yaratilgan admin hisobi bilan alohida kirish
    # edi (Manager tenant-filtrga tushgandan keyin, `/managers` egasining
    # FAQAT o'z kompaniyasini ko'rsatib qoldi).
    session = get_session()
    try:
        c = session.get(Company, company_id)
    finally:
        session.close()
    if not c:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("companies"))
    return _managers_view(
        company_id,
        back_url=url_for("company_edit", company_id=company_id),
        page_title=f"{c.name} — Menejerlar",
    )


# ---------------------------------------------------------------------------
# Individual tekshirish -- Moi Zvonki qo'ng'iroq yozuvlarini lidlar bilan
# solishtirib, menejer HAQIQATDA gaplashdimi tekshiradi. Avval qat'iy
# admin-only edi, endi (2026-08, foydalanuvchi so'rovi) admin xohlagan
# menejerga "individual_check" modulini yoqib bera oladi -- lekin
# CHEGARANI o'zgartirish (pastdagi POST route) baribir faqat admin uchun
# qoladi (bu kompaniya darajasidagi umumiy sozlama).
# ---------------------------------------------------------------------------

@app.route("/individual-tekshirish")
@login_required
@module_required("individual_check")
def individual_check():
    """2026-09, foydalanuvchi ANIQ so'rovi bilan AI qo'ng'iroq-tahlili
    ("AI analiz" tab, transkripsiya + rubrika bahosi) BUTUNLAY OLIB
    TASHLANDI -- xom qo'ng'iroq/audio ro'yxati (Moi Zvonki sinxronizatsiyasi,
    pleer, "shubhali qo'ng'iroq" chegarasi) TO'LIQ ISHLAYDI, tegilmagan.
    Ilgari bu sahifada ikkita tab bor edi ("Audio" / "AI analiz") --
    ikkinchisi yo'qolgani uchun endi tab tuzilishining o'zi kerak emas."""
    days = request.args.get("days", "30")
    try:
        days = max(1, min(90, int(days)))
    except (TypeError, ValueError):
        days = 30

    # 2026-09, foydalanuvchi so'rovi ("hamma joyda sana tanlashni Lead
    # Analytics'dagi kalendarga o'xshatib qil"): eski "oxirgi N kun" maydoni
    # ORQAGA MOSLIK uchun saqlanadi (hech qanday `period` berilmasa), lekin
    # endi taqvim-preset'lar VA aniq sana oralig'i ham tanlash mumkin.
    period = request.args.get("period", "").strip()
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()

    until = None
    if period == "custom" and date_from and date_to:
        bounds = custom_range_bounds_utc(date_from, date_to)
        since, until = bounds if bounds else (dt.datetime.utcnow() - dt.timedelta(days=30), None)
    elif period and period != "custom":
        bounds = _date_preset_bounds_utc(period)
        if bounds:
            since, until = bounds
        else:
            # "maximum" -- filtr umuman qo'yilmasin.
            since, until = dt.datetime(2000, 1, 1), None
        date_from = date_to = ""
    else:
        since = dt.datetime.utcnow() - dt.timedelta(days=days)
        period = ""
        date_from = date_to = ""

    period_label = _period_label(period, date_from, date_to) if period else f"So'nggi {days} kun"

    session = get_session()
    try:
        check = call_analytics.build_individual_check(session, since, until=until)
    finally:
        session.close()

    return render_template(
        "individual_check.html",
        days=days, period=period, date_from=date_from, date_to=date_to, period_label=period_label,
        configured=call_sync.is_configured_for(_current_company()),
        min_real_talk_seconds=call_analytics.get_min_real_talk_seconds(company_id=current_user.company_id),
        **check,
    )


_MANUAL_UPLOAD_ALLOWED_EXTENSIONS = (".mp3", ".wav", ".ogg", ".oga", ".m4a", ".mp4", ".webm")
_MANUAL_UPLOAD_MAX_BYTES = 30 * 1024 * 1024  # 30 MB -- oddiy qo'ng'iroq yozuvi uchun yetarlicha keng chegara


def _manual_upload_audio_format(filename: str, data: bytes) -> str:
    """Fayl kengaytmasidan ANIQ format nomini oladi; noaniq/yo'q bo'lsa
    magic-byte orqali (`call_analysis._detect_magic_format`) aniqlashga
    urinadi, u ham ishlamasa "mp3" (eng keng tarqalgan) ga tushadi."""
    ext = os.path.splitext(filename or "")[1].lower().lstrip(".")
    if ext in ("mp3", "wav", "ogg", "oga", "m4a", "mp4", "webm"):
        return "ogg" if ext == "oga" else ext
    return call_analysis._detect_magic_format(data) or "mp3"


@app.route("/individual-tekshirish/audio-yuklash", methods=["GET", "POST"])
@login_required
@admin_required
def individual_check_upload_audio():
    """2026-08 V6.1, foydalanuvchi ANIQ so'ragan ("bittadan ham audio
    qo'shish mumkin bo'lsin"): Moi Zvonki sinxronizatsiyasidan TASHQARI,
    admin panelda BITTA audio faylni qo'lda yuklab, YANGI qo'ng'iroq
    yozuvi sifatida qo'shish (masalan biror qo'ng'iroq yozuvini alohida
    ro'yxatga qo'shish uchun). 2026-09: bu yerda ilgari audio DARHOL AI
    tahlil qilinardi -- foydalanuvchi ANIQ so'rovi bilan ("audio tahlil
    qilishni o'chirib tashla to'liq") bu qadam olib tashlandi, yozuv
    baribir saqlanadi va ro'yxatda ko'rinadi."""
    from db import Manager as ManagerModel

    if request.method == "GET":
        session = get_session()
        try:
            managers = session.query(ManagerModel).filter_by(is_active=True).order_by(ManagerModel.full_name).all()
            managers_view = [{"id": m.id, "name": m.full_name or m.username} for m in managers]
        finally:
            session.close()
        return render_template("individual_check_upload_audio.html", managers=managers_view)

    file = request.files.get("audio_file")
    if not file or not file.filename:
        flash("Audio fayl tanlanmadi.", "error")
        return redirect(url_for("individual_check_upload_audio"))
    if not file.filename.lower().endswith(_MANUAL_UPLOAD_ALLOWED_EXTENSIONS):
        flash(
            f"Fayl formati qo'llab-quvvatlanmaydi -- ruxsat etilgan kengaytmalar: {', '.join(_MANUAL_UPLOAD_ALLOWED_EXTENSIONS)}",
            "error",
        )
        return redirect(url_for("individual_check_upload_audio"))

    data = file.read()
    if not data:
        flash("Fayl bo'sh.", "error")
        return redirect(url_for("individual_check_upload_audio"))
    if len(data) > _MANUAL_UPLOAD_MAX_BYTES:
        flash(f"Fayl juda katta (maksimal {_MANUAL_UPLOAD_MAX_BYTES // (1024*1024)} MB).", "error")
        return redirect(url_for("individual_check_upload_audio"))

    audio_format = _manual_upload_audio_format(file.filename, data)
    phone_number = (request.form.get("phone_number") or "").strip() or None
    direction = request.form.get("direction") or None
    if direction not in ("incoming", "outgoing"):
        direction = None
    manager_id = request.form.get("manager_id") or None
    try:
        manager_id = int(manager_id) if manager_id else None
    except (TypeError, ValueError):
        manager_id = None

    metadata = call_analysis.probe_audio_metadata(data, audio_format)
    duration_seconds = int(metadata["duration_sec"]) if metadata and metadata.get("duration_sec") else 0

    session = get_session()
    try:
        # 2026-09 xavfsizlik auditi: formadan kelgan `manager_id` ILGARI
        # tekshiruvsiz saqlanardi -- boshqa kompaniyaning menejer ID'si
        # berilsa, o'z qo'ng'iroq yozuvi BEGONA menejerga bog'lanib
        # qolardi (ma'lumot sizmaydi, lekin tenant-chegara buziladi).
        # Endi faqat O'Z kompaniyasining (tenant-filtr) menejeri qabul
        # qilinadi, aks holda bo'sh qoldiriladi.
        if manager_id is not None and session.get(ManagerModel, manager_id) is None:
            manager_id = None

        lead_id = None
        if phone_number:
            key = phone_key9(phone_number)
            if key:
                lead = session.query(Lead).filter(
                    Lead.phone.ilike(f"%{key}%") | Lead.phone2.ilike(f"%{key}%")
                ).first()
                if lead:
                    lead_id = lead.id

        call = CallRecord(
            manager_id=manager_id,
            lead_id=lead_id,
            phone_number=phone_number,
            direction=direction,
            duration_seconds=duration_seconds,
            started_at=dt.datetime.utcnow(),
            uploaded_audio_data=data,
            uploaded_audio_format=audio_format,
            company_id=current_user.company_id,
        )
        session.add(call)
        session.commit()
        call_id = call.id
    finally:
        session.close()

    # 2026-09: ilgari shu yerda audio DARHOL fon oqimida AI tahlil
    # qilinardi (`_analyze_single_call_in_background`) -- foydalanuvchi
    # ANIQ so'rovi bilan ("audio tahlil qilishni o'chirib tashla to'liq")
    # bu qadam olib tashlandi. Yozuv baribir saqlanadi -- ro'yxatda
    # ko'rinadi va pleer orqali tinglash mumkin, shunchaki AI tahlil
    # qilinmaydi.
    flash(f"Audio yuklandi (#{call_id}) -- ro'yxatda ko'rinadi.", "success")
    return redirect(url_for("individual_check"))


def _serve_bytes_with_range(data: bytes, content_type: str) -> Response:
    """2026-08 V6.1: qo'lda yuklangan audio (bazada, xotirada BOR --
    tashqi HTTP yo'q) uchun oddiy, to'g'ri HTTP Range (`Range:
    bytes=start-end`) qo'llab-quvvatlashi -- brauzer pleer davomiylikni
    to'g'ri aniqlashi uchun (`individual_check_audio_proxy`dagi V5 izohiga
    qarang -- xuddi shu bug turi uchun)."""
    total = len(data)
    range_header = request.headers.get("Range")
    if not range_header or not range_header.startswith("bytes="):
        return Response(data, status=200, headers={
            "Content-Type": content_type, "Accept-Ranges": "bytes",
            "Content-Length": str(total), "Cache-Control": "private, max-age=3600",
        })
    try:
        rng = range_header.split("=", 1)[1]
        start_s, end_s = (rng.split("-", 1) + [""])[:2]
        start = int(start_s) if start_s else 0
        end = int(end_s) if end_s else total - 1
        end = min(end, total - 1)
        start = max(0, start)
    except (ValueError, IndexError):
        start, end = 0, total - 1
    if start > end or start >= total:
        return Response(status=416, headers={"Content-Range": f"bytes */{total}"})
    chunk = data[start:end + 1]
    return Response(chunk, status=206, headers={
        "Content-Type": content_type, "Accept-Ranges": "bytes",
        "Content-Length": str(len(chunk)), "Content-Range": f"bytes {start}-{end}/{total}",
        "Cache-Control": "private, max-age=3600",
    })


@app.route("/individual-tekshirish/audio/<int:call_id>")
@login_required
@module_required("individual_check")  # 2026-09 tuzatish: avval yo'q edi -- modul ruxsati bo'lmagan menejer ham call_id orqali istalgan audio yozuvni eshitib olishi mumkin edi
def individual_check_audio_proxy(call_id):
    """2026-08 V5, foydalanuvchi ANIQ so'ragan: AI tahlil tab'idagi audio
    pleer (Audio bo'limi) ba'zan "0:00/0:00" ko'rsatib, ishlamay qolgan. ANIQLANMAGAN,
    lekin ENG EHTIMOLIY sabab: brauzer audio DAVOMIYLIGINI aniqlash uchun
    HTTP Range so'rovi yuboradi -- agar Moi Zvonki'ning imzolangan
    (signed) yozuv havolasi Range'ni QO'LLAB-QUVVATLAMASA yoki noto'g'ri/
    yo'q Content-Type qaytarsa, ba'zi brauzerlar pleerni "0:00/0:00"
    holatida qoldiradi. Bu AUTENTIFIKATSIYA qilingan (`login_required`)
    proxy -- yozuvni SERVER TOMONIDA yuklab oladi (Range so'rovini
    FORWARD qilib) va TO'G'RI `Content-Type`/`Accept-Ranges`/
    `Content-Range` bilan qayta uzatadi. `recording_url`ning o'zi HECH
    QACHON brauzerga to'g'ridan-to'g'ri berilmaydi (login talab qilinishi
    ham shu bilan bog'liq -- ochiq/anonim audio-ulashish EMAS).

    2026-08 V6.1: admin panelda QO'LDA yuklangan (Moi Zvonki'siz,
    `recording_url` yo'q) yozuvlar uchun -- audio bazadan (`uploaded_audio_data`)
    o'qiladi, tashqi HTTP so'rov UMUMAN kerak emas; Range so'rovi ham
    xotiradagi baytlarni bo'lib qaytarish orqali TO'G'RIDAN-TO'G'RI
    qo'llab-quvvatlanadi (audio pleer "0:00/0:00" bugidan qochish uchun
    yuqoridagi V5 yechimi bilan bir xil talab)."""
    import requests as _requests
    from db import CallRecord

    session = get_session()
    try:
        call = session.get(CallRecord, call_id)
        recording_url = call.recording_url if call else None
        uploaded_data = None
        uploaded_format = None
        if call and not recording_url and call.uploaded_audio_format:
            uploaded_data = bytes(call.uploaded_audio_data) if call.uploaded_audio_data else None
            uploaded_format = call.uploaded_audio_format
    finally:
        session.close()

    if uploaded_data:
        return _serve_bytes_with_range(uploaded_data, f"audio/{'mpeg' if uploaded_format == 'mp3' else uploaded_format}")

    if not recording_url:
        abort(404)

    upstream_headers = {}
    range_header = request.headers.get("Range")
    if range_header:
        upstream_headers["Range"] = range_header

    try:
        upstream = _requests.get(recording_url, headers=upstream_headers, stream=True, timeout=30)
    except _requests.RequestException:
        logger.warning("Qo'ng'iroq #%s uchun audio-proxy yuklab olishda xato", call_id)
        abort(502)

    if upstream.status_code not in (200, 206):
        abort(502)

    content_type = upstream.headers.get("Content-Type") or ""
    if not content_type.lower().startswith("audio/"):
        # Moi Zvonki ba'zan noto'g'ri/generic Content-Type qaytarishi
        # mumkin -- brauzer pleer ISHLASHI uchun audio/* MAJBURIY.
        content_type = "audio/mpeg"

    resp_headers = {
        "Content-Type": content_type,
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, max-age=3600",
    }
    for h in ("Content-Length", "Content-Range"):
        if upstream.headers.get(h):
            resp_headers[h] = upstream.headers[h]

    return Response(
        upstream.iter_content(chunk_size=65536),
        status=upstream.status_code,
        headers=resp_headers,
    )


@app.route("/individual-tekshirish/chegara", methods=["POST"])
@login_required
@admin_required
def individual_check_set_threshold():
    """Admin "shubhali qo'ng'iroq" chegarasini (soniyada) o'zgartiradi --
    `call_analytics.MIN_REAL_TALK_SECONDS` standart 60 soniya edi, endi
    bu yerdan sozlanadi (kv_store'da saqlanadi)."""
    days = request.form.get("days", "30")
    period = request.form.get("period", "")
    date_from = request.form.get("date_from", "")
    date_to = request.form.get("date_to", "")
    value = request.form.get("min_real_talk_seconds", "").strip()
    try:
        seconds = int(value)
        if seconds < 0:
            raise ValueError
        call_analytics.set_min_real_talk_seconds(seconds, company_id=current_user.company_id)
        flash(f"Chegara {seconds} soniyaga o'rnatildi.", "success")
    except (TypeError, ValueError):
        flash("Noto'g'ri qiymat -- butun son (soniya) kiriting.", "error")
    # 2026-09: tanlangan sana/davr saqlanib qolsin (avval faqat `days`
    # qaytarilardi -- kalendar orqali aniq oraliq tanlangan bo'lsa, chegarani
    # saqlagach sahifa yana standart 30-kunlik ko'rinishga qaytib ketardi).
    return redirect(url_for("individual_check", days=days, period=period or None, date_from=date_from or None, date_to=date_to or None))


# ---------------------------------------------------------------------------
# Nastroyka (Sozlamalar) -- 2026-09, foydalanuvchi so'rovi: eski bitta uzun
# sahifa 7 ta forma/bo'limni bitta joyga siqib qo'ygan edi ("juda g'alati,
# tushunarsiz bo'lib qolgan"). Endi "/sozlamalar" FAQAT kartochkali bosh
# sahifa (GET) -- har bir bo'lim (Umumiy/CPL/Telegram/Funksiyalar/AI/
# Javobsiz savollar) o'zining ALOHIDA sahifasiga ochiladi. Endpoint nomi
# "settings_hub" va URL "/sozlamalar" ATAYLAB o'zgarmadi -- eski havolalar
# (sidebar, individual_check.html, testlar) buzilmasin. Barcha bo'lim
# sahifalarining POST amal-ishlov mantiqi (eski "action" branch'lari) bitta
# umumiy `_handle_settings_post()` funksiyasiga ko'chirildi -- 6 marta
# takrorlanmasin.
# ---------------------------------------------------------------------------

def _handle_settings_post(session, action):
    """Sozlamalar bo'limlarining barcha POST amallari. Oldin `settings_hub()`
    ichida 7 ta "action" branch sifatida edi -- endi har bir bo'lim sahifasi
    (settings_general/cpl/telegram/modules/ai/unanswered) shu bitta
    funksiyani chaqiradi (flash orqali natija bildiriladi, hech narsa
    qaytarilmaydi -- chaqiruvchi o'zi kerakli sahifaga redirect qiladi)."""
    if current_user.role != "admin":
        flash("Bu sozlamani faqat admin o'zgartira oladi.", "error")
        return

    if action == "set_min_sale":
        raw = request.form.get("min_sale_amount", "").strip()
        try:
            value = float(raw)
            if value < 0:
                raise ValueError
            kpi_bonus.set_min_sale_amount(value, company_id=current_user.company_id)
            flash(f"Minimal sotuv summasi {value:,.0f} so'mga o'rnatildi (bu chegaradan kichik sotuvlar KPI/bonusga kirmaydi).".replace(",", " "), "success")
        except (TypeError, ValueError):
            flash("Noto'g'ri qiymat -- summani raqam ko'rinishida kiriting.", "error")

    elif action == "set_kpi_config":
        if request.form.get("reset") == "1":
            kpi_bonus.set_kpi_config({}, company_id=current_user.company_id)
            flash(lang_module.translate("kpi_cfg.reset_done", g.lang), "success")
        else:
            def _tiers(field):
                out = []
                for line in (request.form.get(field) or "").splitlines():
                    parts = [p.strip().replace(" ", "") for p in line.replace(":", "=").split("=")]
                    if len(parts) == 2 and parts[0] and parts[1]:
                        out.append([parts[0], parts[1]])
                return out
            raw = {k: request.form.get(k) for k in (
                "salary_fixed", "activation_first_fixed", "activation_second_fixed", "activation_percent",
                "repeat_window_days", "survival_min_sales", "daily_calls_norm",
                "turnover_top", "turnover_step", "turnover_step_bonus",
            ) if request.form.get(k) not in (None, "")}
            raw["progressive_tiers"] = _tiers("progressive_tiers")
            raw["turnover_tiers"] = _tiers("turnover_tiers")
            kpi_bonus.set_kpi_config(raw, company_id=current_user.company_id)
            flash(lang_module.translate("kpi_cfg.saved", g.lang), "success")

    elif action == "set_usd_rate":
        raw = request.form.get("usd_to_uzs_rate", "").strip()
        try:
            value = float(raw)
            if value <= 0:
                raise ValueError
            kpi_bonus.set_usd_to_uzs_rate(value, company_id=current_user.company_id)
            flash(f"Dollar/so'm kursi 1$ = {value:,.0f} so'mga o'rnatildi (ROI hisobida ishlatiladi).".replace(",", " "), "success")
        except (TypeError, ValueError):
            flash("Noto'g'ri qiymat -- kursni raqam ko'rinishida kiriting.", "error")

    elif action == "set_telegram":
        manager_id = request.form.get("manager_id", "")
        m = session.get(Manager, int(manager_id)) if manager_id.isdigit() else None
        if m:
            new_value = request.form.get("telegram_user_id", "").strip() or None
            m.telegram_user_id = new_value
            session.commit()
            flash(f"{m.full_name or m.username} uchun Telegram ID {'yangilandi' if new_value else 'o‘chirildi'}.", "success")
        else:
            flash("Menejer topilmadi.", "error")

    elif action == "resolve_unanswered":
        q_id = request.form.get("question_id", "")
        q = session.get(AssistantUnanswered, int(q_id)) if q_id.isdigit() else None
        if q:
            q.is_resolved = True
            session.commit()
            flash("Savol hal qilingan deb belgilandi.", "success")

    elif action == "set_disabled_modules":
        # 2026-09, foydalanuvchi so'rovi ("funksionalni ochirib
        # turish mumkin bolsin"): checkbox qilib belgilangan
        # bo'limlar YOQIQ qoladi, belgilanmaganlari O'CHADI --
        # lekin FAQAT tarif ruxsat bergan bo'limlar orasida
        # (`plans.modules_for_plan`), aks holda tarifda umuman
        # yo'q bo'lim "yoqilgan" bo'lib ko'rinib qolishi mumkin.
        company_row = session.get(Company, current_user.company_id) if current_user.company_id else None
        if company_row is not None:
            allowed_by_plan = set(plans.modules_for_plan(company_row.plan)) & set(permissions.TOGGLEABLE_MODULE_KEYS)
            checked = set(request.form.getlist("enabled_modules"))
            newly_disabled = [key for key in allowed_by_plan if key not in checked]
            company_row.disabled_modules = permissions.serialize_disabled_modules(newly_disabled)
            session.commit()
            g.pop("_company_cache", None)
            flash("Bo'limlar sozlamasi saqlandi.", "success")
        else:
            flash(lang_module.translate("common.company_not_found", g.lang), "error")

    elif action == "set_cpl_rules":
        # 2026-09, foydalanuvchi so'rovi ("bulani webda nastruykidan
        # belgilidigan qil"): target avtomatik o'chirish chegaralari
        # endi shu yerdan o'zgartiriladi (avval faqat
        # business_rules.json faylida, deploy talab qilardi).
        fields = {
            "target_cpa_usd": "Maqsad/ideal CPL",
            "cpl_hard_kill_usd": "CPL o'chirish chegarasi",
            "cpl_hard_kill_min_spend_usd": "Minimal sinov xarajati",
            "cpl_hard_kill_zero_lead_usd": "Lead yo'q holatda o'chirish chegarasi",
        }
        errors = []
        parsed = {}
        for key, label in fields.items():
            raw = request.form.get(key, "").strip()
            try:
                value = float(raw)
                if value < 0:
                    raise ValueError
                parsed[key] = value
            except (TypeError, ValueError):
                errors.append(f"“{label}” -- noto'g'ri qiymat, musbat raqam kiriting.")
        if errors:
            for e in errors:
                flash(e, "error")
        else:
            for key, value in parsed.items():
                orchestrator.set_business_rule(key, value, company_id=current_user.company_id)
            flash(
                "CPL/target chegaralari saqlandi -- keyingi tekshiruv "
                "(har 15 daqiqada, CPL hard-kill) yangi qiymatlarni ishlatadi.",
                "success",
            )

    elif action == "set_business_profile":
        # 2026-09, foydalanuvchi so'rovi ("nastroykada... kompaniya haqida
        # ma'lumotlarni qo'shish mumkin bo'lsin"): xuddi ro'yxatdan o'tish
        # sahifasidagi bilan bir xil maydonlar -- shu yerda istalgan vaqtda
        # to'ldirish/tahrirlash mumkin. `business_profile.py`dagi ro'yxatlar
        # bilan bir xil manba (`BUSINESS_CATEGORIES`/`BUSINESS_PROFILE_QUESTIONS`).
        company_row = session.get(Company, current_user.company_id) if current_user.company_id else None
        if company_row is not None:
            category = request.form.get("business_category", "").strip() or None
            if category not in dict(business_profile.BUSINESS_CATEGORIES):
                category = None
            company_row.business_category = category
            company_row.business_category_note = request.form.get("business_category_note", "").strip() or None
            answers = {
                key: request.form.get(f"bp_{key}", "").strip()
                for key, *_ in business_profile.BUSINESS_PROFILE_QUESTIONS
            }
            company_row.business_profile_answers = business_profile.serialize_business_profile_answers(answers)
            session.commit()
            g.pop("_company_cache", None)
            flash(lang_module.translate("business_profile.saved_flash", g.lang), "success")
        else:
            flash(lang_module.translate("common.company_not_found", g.lang), "error")

    elif action == "toggle_ai_features":
        company_row = session.get(Company, current_user.company_id) if current_user.company_id else None
        if company_row is not None:
            company_row.ai_features_disabled = request.form.get("ai_features_disabled") == "1"
            session.commit()
            g.pop("_company_cache", None)
            flash(
                "AI-yordamchi o'chirildi."
                if company_row.ai_features_disabled else
                "AI-yordamchi yoqildi.",
                "success",
            )
        else:
            flash(lang_module.translate("common.company_not_found", g.lang), "error")

    elif action == "set_cpl_mode":
        mode = request.form.get("cpl_mode", "")
        if mode in orchestrator.CPL_MODES:
            orchestrator.set_cpl_mode(mode, company_id=current_user.company_id)
            flash(lang_module.translate(f"settings_cpl.mode_saved_{mode}", g.lang), "success")
        else:
            flash(lang_module.translate("settings_cpl.mode_invalid", g.lang), "error")

    elif action == "toggle_auto_watch":
        # 2026-09, foydalanuvchi so'rovi ("barchada bu narsa bo'lsin, lekin
        # ulanayotganda, ya'ni dostuplar olinsin, yoqsin o'zi odam"):
        # soatlik AI audit/harakat tsikli (`scheduler.job_watch_cycle`) endi
        # HAR BIR kompaniyaga ochiq, lekin admin O'ZI shu yerdan yoqishi
        # kerak (standart holati o'chiq -- qarang db.py: Company.auto_watch_enabled).
        company_row = session.get(Company, current_user.company_id) if current_user.company_id else None
        if company_row is not None:
            company_row.auto_watch_enabled = request.form.get("auto_watch_enabled") == "1"
            session.commit()
            g.pop("_company_cache", None)
            flash(
                "Soatlik avtomatik AI audit/tuzatish yoqildi -- Telegram guruhingiz "
                "sozlangan bo'lishi kerak (Sozlamalar → Telegram)."
                if company_row.auto_watch_enabled else
                "Soatlik avtomatik AI audit/tuzatish o'chirildi.",
                "success",
            )
        else:
            flash(lang_module.translate("common.company_not_found", g.lang), "error")

    elif action == "set_moizvonki":
        # 2026-09, Item J auditi (🔴 KRITIK, 7-band -- "Moy Zvonki call-sync
        # hardcoded to one company"): ILGARI Moi Zvonki FAQAT platforma
        # egasi uchun, global ENV o'zgaruvchilari orqali (Render dashboard)
        # sozlanardi -- boshqa HECH QANDAY kompaniya o'z qo'ng'iroq
        # tizimini ulay olmasdi. Endi har bir kompaniya admin shu yerdan
        # O'Z hisobini ulaydi.
        company_row = session.get(Company, current_user.company_id) if current_user.company_id else None
        if company_row is None:
            flash(lang_module.translate("common.company_not_found", g.lang), "error")
        else:
            address = request.form.get("moizvonki_api_address", "").strip().rstrip("/")
            user_name = request.form.get("moizvonki_user_name", "").strip()
            api_key = request.form.get("moizvonki_api_key", "").strip()
            if not address or not user_name or not api_key:
                flash("Manzil, ADMIN login(email) va API kalit -- barchasi majburiy.", "error")
            else:
                # XAVFSIZLIK (Meta CAPI'dagi `verify_dataset_credentials()`
                # bilan bir xil naqsh): saqlashdan OLDIN Moi Zvonki'ning
                # o'ziga haqiqiy so'rov yuborib tekshiramiz -- noto'g'ri
                # manzil/login/kalit HECH QACHON bazaga yozilmaydi.
                try:
                    call_sync.verify_credentials(address, api_key, user_name)
                except call_sync.MoiZvonkiError as e:
                    flash(f"Moi Zvonki ulanishi tekshiruvdan o'tmadi: {e}", "error")
                except Exception:
                    logger.exception("Moi Zvonki tekshiruvida kutilmagan xatolik (company_id=%s)", company_row.id)
                    flash("Moi Zvonki bilan bog'lanishda kutilmagan xatolik yuz berdi.", "error")
                else:
                    company_row.moizvonki_api_address = address
                    company_row.moizvonki_user_name = user_name
                    company_row.set_moizvonki_api_key(api_key)
                    session.commit()
                    flash(
                        "Mening qo'ng'iroqlarim (Moi Zvonki) ulanishi saqlandi -- keyingi "
                        "sinxronizatsiya tsiklidan (20 daqiqagacha) boshlab qo'ng'iroqlar "
                        "\"Audio\" bo'limida ko'rina boshlaydi.",
                        "success",
                    )

    elif action == "disconnect_moizvonki":
        company_row = session.get(Company, current_user.company_id) if current_user.company_id else None
        if company_row is not None:
            company_row.moizvonki_api_address = None
            company_row.moizvonki_user_name = None
            company_row.moizvonki_api_key = None
            session.commit()
            flash("Moi Zvonki ulanishi uzildi.", "success")
        else:
            flash(lang_module.translate("common.company_not_found", g.lang), "error")


@app.route("/sozlamalar")
@login_required
@module_required("settings")
def settings_hub():
    # 2026-09, foydalanuvchi so'rovi ("capi ni ... hammasini avtomatik qil"):
    # CAPI holati HAR BIR kompaniya uchun O'ZINING reklama hisobi ulanganda
    # avtomatik topilgan `meta_pixel_id`ga qarab hisoblanadi (eski global
    # ENV'ga emas).
    company = _current_company()
    capi_configured = bool(company and meta_events.capi_credentials_configured(company))
    capi_has_ad_account = bool(company and company.meta_ad_account_id)

    # Kartochkalardagi qisqa raqamlar (badge) -- faqat admin ko'radi,
    # chunki quyidagi bo'limlarning bari admin-only.
    summary = None
    if current_user.role == "admin":
        session = get_session()
        try:
            unresolved_count = session.query(AssistantUnanswered).filter_by(is_resolved=False).count()
        finally:
            session.close()
        module_toggle_count = 0
        if company is not None:
            allowed_by_plan = set(plans.modules_for_plan(company.plan))
            module_toggle_count = len([
                key for key, _ in permissions.MODULES
                if key in allowed_by_plan and key in permissions.TOGGLEABLE_MODULE_KEYS
            ])
        summary = {
            "unresolved_count": unresolved_count,
            "module_toggle_count": module_toggle_count,
            "ai_plan_supports": bool(company and plans.get_plan(company.plan).ai_enabled),
            "ai_features_disabled": bool(company and company.ai_features_disabled),
            # 2026-09, foydalanuvchi so'rovi ("kompaniya ma'lumotlari...
            # to'ldirish kerak degan narsa bo'lsin"): Sozlamalar kartasida
            # ham "to'ldirilmagan" belgisi ko'rsatish uchun.
            "business_profile_filled": business_profile.is_profile_filled(company),
        }

    return render_template(
        "settings_hub.html",
        capi_configured=capi_configured,
        capi_has_ad_account=capi_has_ad_account,
        summary=summary,
    )


@app.route("/sozlamalar/umumiy", methods=["GET", "POST"])
@login_required
@module_required("settings")
def settings_general():
    session = get_session()
    try:
        if request.method == "POST":
            _handle_settings_post(session, request.form.get("action"))
            return redirect(url_for("settings_general"))
        company_row = session.get(Company, current_user.company_id) if current_user.company_id else None
        return render_template(
            "settings_general.html",
            min_sale_amount=kpi_bonus.get_min_sale_amount(company_id=current_user.company_id),
            min_real_talk_seconds=call_analytics.get_min_real_talk_seconds(company_id=current_user.company_id),
            usd_to_uzs_rate=kpi_bonus.get_usd_to_uzs_rate(company_id=current_user.company_id),
            kpi_cfg=kpi_bonus.get_kpi_config(current_user.company_id),
            moizvonki_configured=bool(company_row and company_row.is_moizvonki_configured()),
            moizvonki_api_address=(company_row.moizvonki_api_address if company_row else None),
            moizvonki_user_name=(company_row.moizvonki_user_name if company_row else None),
        )
    finally:
        session.close()


@app.route("/sozlamalar/cpl", methods=["GET", "POST"])
@login_required
@module_required("settings")
@admin_required
def settings_cpl():
    session = get_session()
    try:
        if request.method == "POST":
            _handle_settings_post(session, request.form.get("action"))
            return redirect(url_for("settings_cpl"))
        cpl_rules = {
            "target_cpa_usd": orchestrator.get_business_rule("target_cpa_usd", company_id=current_user.company_id),
            "cpl_hard_kill_usd": orchestrator.get_business_rule("cpl_hard_kill_usd", company_id=current_user.company_id),
            "cpl_hard_kill_min_spend_usd": orchestrator.get_business_rule("cpl_hard_kill_min_spend_usd", company_id=current_user.company_id),
            "cpl_hard_kill_zero_lead_usd": orchestrator.get_zero_lead_kill_usd(
                orchestrator.get_business_rule("cpl_hard_kill_usd", company_id=current_user.company_id),
                company_id=current_user.company_id,
            ),
        }
        company_row = session.get(Company, current_user.company_id) if current_user.company_id else None
        auto_watch_enabled = bool(company_row and company_row.is_auto_watch_enabled())
        has_telegram_group = bool(company_row and company_row.telegram_group_id)
        return render_template(
            "settings_cpl.html", cpl_rules=cpl_rules,
            auto_watch_enabled=auto_watch_enabled, has_telegram_group=has_telegram_group,
            cpl_mode=orchestrator.get_cpl_mode(current_user.company_id),
            max_auto_pauses=orchestrator.MAX_AUTO_PAUSES_PER_DAY,
        )
    finally:
        session.close()


@app.route("/reklama/<ad_id>/qayta-yoqish", methods=["POST"])
@login_required
@module_required("target")
@admin_required
def resume_auto_paused_ad(ad_id):
    """PLAN 4-bosqich: avtomatik pauzani bir bosishda bekor qilish. Faqat SHU
    kompaniya jurnalida biz pauza qilgan reklama -- begona ID'ni yoqib bo'lmaydi.
    Qayta yoqilgan reklamaga CPL himoyasi 7 kun tegmaydi (egasi qarori)."""
    session = get_session()
    try:
        row = (
            session.query(AdAutoActionLog)
            .filter(AdAutoActionLog.ad_id == ad_id, AdAutoActionLog.action == "paused")
            .order_by(AdAutoActionLog.created_at.desc()).first()
        )
        ad_name = row.ad_name if row else None
    finally:
        session.close()
    if row is None:
        flash("Bu reklama avtomatik pauza jurnalida topilmadi.", "error")
        return redirect(url_for("dashboard"))
    token, _account = _company_meta_creds(_current_company())
    if not token:
        flash("Meta hisobi ulanmagan -- avval Hisoblarni ulash bo'limidan ulang.", "error")
        return redirect(url_for("dashboard"))
    try:
        orchestrator._execute_and_verify_status(ad_id, "ACTIVE", access_token=token)
    except Exception as e:  # noqa: BLE001
        flash(f"Reklamani yoqib bo'lmadi: {meta_api.safe_error_message(e)}", "error")
        return redirect(url_for("dashboard"))
    orchestrator._record_auto_action(
        current_user.company_id, ad_id, ad_name or ad_id, "resumed",
        f"Qo'lda qayta yoqildi ({current_user.username})",
    )
    flash(f"✅ {ad_name or ad_id} qayta yoqildi. CPL himoyasi unga 7 kun tegmaydi.", "success")
    return redirect(url_for("dashboard"))


@app.route("/sozlamalar/telegram", methods=["GET", "POST"])
@login_required
@module_required("settings")
@admin_required
def settings_telegram():
    session = get_session()
    try:
        if request.method == "POST":
            _handle_settings_post(session, request.form.get("action"))
            return redirect(url_for("settings_telegram"))
        managers_all = session.query(Manager).filter_by(is_active=True).order_by(Manager.full_name).all()
        manager_rows = [
            {"id": m.id, "name": m.full_name or m.username, "telegram_user_id": m.telegram_user_id}
            for m in managers_all
        ]
        return render_template("settings_telegram.html", managers=manager_rows)
    finally:
        session.close()


@app.route("/sozlamalar/funksiyalar", methods=["GET", "POST"])
@login_required
@module_required("settings")
@admin_required
def settings_modules():
    session = get_session()
    try:
        if request.method == "POST":
            _handle_settings_post(session, request.form.get("action"))
            return redirect(url_for("settings_modules"))
        # 2026-09, foydalanuvchi so'rovi ("funksionalni ochirib turish
        # mumkin bolsin misol audio tahlilini ochirib turish mumkin
        # bolsin"): admin o'zining tarifiga kirgan bo'limlarni bu yerdan
        # yoqib/o'chira oladi (permissions.py: has_module shu
        # Company.disabled_modules'ni o'qiydi).
        company_row = session.get(Company, current_user.company_id) if current_user.company_id else None
        module_toggle_rows = []
        if company_row is not None:
            allowed_by_plan = set(plans.modules_for_plan(company_row.plan))
            disabled_now = set(permissions.parse_disabled_modules(company_row.disabled_modules))
            module_toggle_rows = [
                {"key": key, "label": label, "enabled": key not in disabled_now}
                for key, label in permissions.MODULES
                if key in allowed_by_plan and key in permissions.TOGGLEABLE_MODULE_KEYS
            ]
        return render_template("settings_modules.html", module_toggle_rows=module_toggle_rows)
    finally:
        session.close()


@app.route("/sozlamalar/ai", methods=["GET", "POST"])
@login_required
@module_required("settings")
@admin_required
def settings_ai():
    session = get_session()
    try:
        if request.method == "POST":
            _handle_settings_post(session, request.form.get("action"))
            return redirect(url_for("settings_ai"))
        # 2026-09: ilgari bu tugma AI qo'ng'iroq-tahlili + AI-yordamchini
        # BIRGA o'chirar edi -- qo'ng'iroq-tahlili butunlay olib
        # tashlangani uchun (foydalanuvchi so'rovi) endi FAQAT
        # AI-yordamchi vidjetini yoqadi/o'chiradi.
        company_row = session.get(Company, current_user.company_id) if current_user.company_id else None
        ai_plan_supports = bool(company_row and plans.get_plan(company_row.plan).ai_enabled)
        ai_features_disabled = bool(company_row and company_row.ai_features_disabled)
        return render_template(
            "settings_ai.html",
            ai_plan_supports=ai_plan_supports,
            ai_features_disabled=ai_features_disabled,
        )
    finally:
        session.close()


@app.route("/sozlamalar/savollar", methods=["GET", "POST"])
@login_required
@module_required("settings")
@admin_required
def settings_unanswered():
    session = get_session()
    try:
        if request.method == "POST":
            _handle_settings_post(session, request.form.get("action"))
            return redirect(url_for("settings_unanswered"))
        unanswered_rows = (
            session.query(AssistantUnanswered)
            .order_by(AssistantUnanswered.is_resolved.asc(), AssistantUnanswered.created_at.desc())
            .limit(50)
            .all()
        )
        unanswered = [
            {
                "id": u.id, "question": u.question,
                "manager_name": u.manager_name or "—",
                "created_at": u.created_at, "is_resolved": u.is_resolved,
            }
            for u in unanswered_rows
        ]
        return render_template("settings_unanswered.html", unanswered=unanswered)
    finally:
        session.close()


# ---------------------------------------------------------------------------
# SMM hisobot -- Instagram Business va Facebook Page uchun to'liq organik
# statistika (obunachilar o'sishi, postlar, qamrov, engagement). QAT'IY
# "target" modul huquqiga bog'liq -- chap menyuda "Target" bo'limi ichida
# (SMM hisobot) sifatida ko'rinadi.
# ---------------------------------------------------------------------------

@app.route("/smm")
@login_required
@module_required("target")
def smm_report():
    # 2026-09, foydalanuvchi so'rovi: "bugun/shu hafta/o'tgan hafta/shu oy/
    # o'tgan oy/shu yil bo'yicha ko'rish kerak" -- eski "so'nggi N kun"
    # aylanma oyna o'rniga ANIQ taqvim davri (`?preset=`). `?days=N` hali
    # ham qo'llab-quvvatlanadi ("Boshqa (so'nggi N kun)" maydoni orqali) --
    # `preset` berilgan bo'lsa u USTUN turadi.
    # 2026-09, foydalanuvchi so'rovi ("hamma joyda sana tanlashni Lead
    # Analytics'dagi kalendarga o'xshatib qil"): tayyor preset'lardan
    # TASHQARI endi aniq (ixtiyoriy) sana oralig'i ham tanlash mumkin
    # (`?preset=custom&date_from=...&date_to=...`).
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()
    preset = request.args.get("preset")
    is_custom = preset == "custom" and bool(date_from) and bool(date_to)
    if not is_custom:
        date_from = date_to = ""
        if preset not in smm_analytics.PERIOD_PRESET_KEYS:
            preset = None
    days = None
    if not preset and not is_custom:
        days_raw = request.args.get("days")
        if days_raw:
            try:
                days = max(1, min(365, int(days_raw)))
            except (TypeError, ValueError):
                days = None
        if days is None:
            preset = smm_analytics.DEFAULT_PRESET

    session = get_session()
    try:
        report = smm_analytics.build_smm_report(
            session, days=days, preset=preset,
            date_from=date_from or None, date_to=date_to or None,
        )
    finally:
        session.close()

    # MUHIM: `report` ichida ALLAQACHON "days"/"preset"/"period_label" kaliti
    # bor (`build_smm_report` o'zi qaytaradi) -- bu yerda ularni YANA alohida
    # berish "got multiple values for keyword argument" TypeError'iga olib
    # kelardi (2026-08, foydalanuvchi topgan xato). Faqat `report`dagi
    # qiymatlar ishlatiladi.
    # 2026-09, multi-tenant: "ulangan/ulanmagan" va "sinxronizatsiya holati"
    # endi JORIY kompaniyaning O'Z ulanishiga qaraydi -- avval bu yerda
    # HAMISHA global (ENV) holat ko'rsatilardi, garchi ko'rib turgan
    # kompaniya boshqa hisob ulagan (yoki umuman ulamagan) bo'lsa ham.
    company = _current_company()
    return render_template(
        "smm.html",
        configured=smm_sync.is_configured(company),
        sync_status=smm_sync.get_last_status(company.id if company else None),
        smm_period_presets=smm_analytics.PERIOD_PRESETS,
        date_from=date_from, date_to=date_to,
        **report,
    )


@app.route("/instagram-xabarlar")
@login_required
@module_required("target")
def instagram_dm():
    """Instagram Direct (DM) suhbatlari -- to'liq gaplashish oynasi (2026-09,
    foydalanuvchi so'rovi: "habarlar joyida bombosh ... manager jovob
    berolidigan qilishim kerak ... gaplashish joyini suhbat oborilsin shu
    yerda"): chap tomonda suhbatlar ro'yxati, o'ng tomonda tanlangan
    suhbatning to'liq yozishmasi + menejer javob yoza oladigan maydon
    (`instagram_dm_reply` route'i yuboradi).

    `ig_dm_sync.py` fonda har 15 daqiqada Meta'dan yangilaydi,
    `ig_dm_analysis.py` har 2-3 soatda AI bahosini yangilaydi -- BU sahifa
    odatda ALLAQACHON saqlangan holatni ko'rsatadi, lekin ikkita ISTISNO
    bor (ikkalasi ham AI ISHLATMAYDI, faqat arzon Graph API o'qish):
      - `?c=<id>` bilan bitta suhbat ochilganda -- SHU suhbat darhol
        Meta'dan yangilanadi (`ig_dm_sync.refresh_conversation`), chunki
        menejer ochib o'tirgan chatda eski xabar ko'rinishi yaramaydi.
      - `?refresh=1` bilan -- BUTUN ro'yxat qo'lda qayta tortiladi
        (`ig_dm_sync.sync_once`) -- "nega bombosh" degan holatni menejer
        o'zi darhol tekshirib ko'rishi uchun (15 daqiqa kutmasdan)."""
    company = _current_company()
    selected_id = request.args.get("c", type=int)
    only_unanswered = request.args.get("filter") == "unanswered"
    refresh_error = None

    # 2026-09, foydalanuvchi so'rovi ("Instagram DM tahlilini ko'rinadigan
    # qilish"): pastdagi suhbatlar ro'yxati/badge'lar HAR DOIM "hozirgi
    # holat"ni ko'rsatadi (o'zgarishsiz), lekin endi sahifa boshida DAVR
    # bo'yicha tahlil (trend, o'rtacha javob vaqti, davr taqsimoti) ham bor
    # -- boshqa sahifalar bilan bir xil umumiy kalendar-tanlagich orqali.
    dm_period = request.args.get("period", "last_30d")
    dm_date_from = request.args.get("date_from", "").strip()
    dm_date_to = request.args.get("date_to", "").strip()
    if dm_period != "custom" or not (dm_date_from and dm_date_to):
        dm_date_from = dm_date_to = None
    if dm_period == "custom" and dm_date_from and dm_date_to:
        bounds = custom_range_bounds_utc(dm_date_from, dm_date_to)
        dm_since, dm_until = bounds if bounds else (None, None)
    else:
        bounds = _date_preset_bounds_utc(dm_period)
        dm_since, dm_until = bounds if bounds else (None, None)
    dm_period_label = _period_label(dm_period, dm_date_from, dm_date_to)

    if company is not None and request.args.get("refresh"):
        try:
            result = ig_dm_sync.sync_once(company=_MetaCreds(company))
        except Exception as e:
            # Tarmoq/proxy darajasidagi kutilmagan xato -- bu tugma HTTP
            # so'rov ichida chaqiriladi, shuning uchun sahifani 500 bilan
            # qulatmasdan, xatoni banner sifatida ko'rsatishi kerak.
            logger.exception("IG DM: qo'lda 'Yangilash' bosilganda kutilmagan xato")
            result = {"errors": [meta_api.safe_error_message(e)]}
        if result.get("errors"):
            refresh_error = result["errors"][0]
        elif not result.get("configured"):
            pass
        else:
            flash(f"Yangilandi -- {result.get('conversations_checked', 0)} suhbat tekshirildi, {result.get('new_messages', 0)} yangi xabar.", "success")

    session = get_session()
    try:
        if company is not None and selected_id:
            conv = session.get(IgDmConversation, selected_id)
            if conv is not None and ig_dm_sync.is_configured(company):
                live = ig_dm_sync.refresh_conversation(company, conv)
                if live.get("error"):
                    refresh_error = live["error"]
                session.expire_all()  # refresh_conversation boshqa session'da commit qildi -- shu yerdagi keshni tozalash kerak

        report = ig_dm_analytics.build_dm_report(session)
        dm_analytics = ig_dm_analytics.build_period_analytics(session, dm_since, dm_until)

        selected = None
        messages = []
        if selected_id:
            selected = next((c for c in report["conversations"] if c["id"] == selected_id), None)
            if selected:
                msg_rows = (
                    session.query(IgDmMessage)
                    .filter_by(conversation_id=selected_id)
                    .order_by(IgDmMessage.sent_at.asc(), IgDmMessage.id.asc())
                    .all()
                )
                messages = [{"sender": m.sender, "text": m.text, "sent_at": m.sent_at} for m in msg_rows]

        templates_rows = (
            session.query(CannedReply)
            .order_by(CannedReply.sort_order.asc(), CannedReply.id.asc())
            .all()
        ) if company is not None else []
        canned_replies = [{"id": t.id, "title": t.title, "text": t.text} for t in templates_rows]
    finally:
        session.close()

    conversations = report["conversations"]
    if only_unanswered:
        conversations = [c for c in conversations if c["is_unanswered"]]

    return render_template(
        "instagram_dm.html",
        configured=ig_dm_sync.is_configured(company) if company is not None else False,
        sync_status=ig_dm_sync.get_last_status(company.id if company is not None else None),
        unanswered_alert_minutes=ig_dm_sync.UNANSWERED_ALERT_MINUTES,
        stats=report["stats"],
        conversations=conversations,
        selected=selected,
        selected_id=selected_id,
        messages=messages,
        only_unanswered=only_unanswered,
        canned_replies=canned_replies,
        refresh_error=refresh_error,
        dm_analytics=dm_analytics,
        dm_period=dm_period, dm_period_label=dm_period_label,
        dm_date_from=dm_date_from or "", dm_date_to=dm_date_to or "",
        hot_leads=ig_hot_leads.get_settings(company.id) if company is not None else None,
    )


class _MetaCreds:
    """`ig_dm_sync.sync_once(company=...)`ga uzatish uchun yengil obyekt --
    `_current_company()` allaqachon session'dan uzilgan (expunged) qator
    qaytaradi, lekin `sync_once` faqat to'rtta maydonni (`id`,
    `meta_page_id`, `meta_access_token` -- DEKODLANGAN holda,
    `ig_dm_sync_since`) kutadi (`ig_dm_sync._CompanyCreds` bilan bir xil
    naqsh).

    2026-09 BUG TUZATILDI (foydalanuvchi topdi): `ig_dm_sync_since`
    bu yerda UNUTILGAN edi -- shu sabab qo'lda "Yangilash" tugmasi
    (pastdagi `?refresh=1` yo'li) `since` filtrisiz, HAR SAFAR akkauntning
    BUTUN tarixini qayta so'rardi (fon rejadagi avtomatik
    `sync_all_companies()` esa to'g'ri ishlardi -- faqat shu QO'LDA
    tugma buzuq edi)."""
    def __init__(self, company):
        self.id = company.id
        self.meta_page_id = company.meta_page_id
        self.meta_access_token = company.get_meta_access_token()
        self.ig_dm_sync_since = company.ig_dm_sync_since


@app.route("/instagram-xabarlar/reply", methods=["POST"])
@login_required
@module_required("target")
def instagram_dm_reply():
    """Menejer Instagram DM suhbatiga to'g'ridan-to'g'ri ilova ICHIDAN javob
    yozadi (2026-09, foydalanuvchi so'rovi: "bu yerda manager jovob
    berolidigan qilishim kerak"). Meta'ning "Send API"siga yuboradi
    (`meta_api.send_instagram_message`), muvaffaqiyatli bo'lsa yozishma
    tarixiga ("business" sifatida) saqlaydi va suhbatni "javob berilgan"
    holatiga o'tkazadi -- keyingi 15 daqiqalik fon sinxronizatsiyasini
    kutish shart emas."""
    conversation_id = request.form.get("conversation_id", type=int)
    text = (request.form.get("text") or "").strip()
    company = _current_company()

    if not conversation_id or not text:
        flash("Xabar matni bo'sh bo'lishi mumkin emas.", "error")
        return redirect(url_for("instagram_dm", c=conversation_id))

    if company is None or not ig_dm_sync.is_configured(company):
        flash("Instagram ulanmagan -- javob yuborib bo'lmadi.", "error")
        return redirect(url_for("instagram_dm", c=conversation_id))

    session = get_session()
    try:
        conv = session.get(IgDmConversation, conversation_id)
        if conv is None or not conv.customer_ig_id:
            flash("Bu suhbat topilmadi (yoki mijozning Instagram ID'i noma'lum).", "error")
            return redirect(url_for("instagram_dm", c=conversation_id))

        try:
            meta_api.send_instagram_message(
                conv.customer_ig_id, text,
                page_id=company.meta_page_id, access_token=company.get_meta_access_token(),
            )
        except meta_api.MetaAPIError as e:
            flash(ig_dm_sync.friendly_send_error(e), "error")
            return redirect(url_for("instagram_dm", c=conversation_id))

        now = dt.datetime.utcnow()
        session.add(IgDmMessage(
            conversation_id=conv.id, sender="business", text=text,
            sent_at=now, company_id=conv.company_id,
        ))
        conv.message_count = (conv.message_count or 0) + 1
        conv.last_message_at = now
        conv.last_message_text = text
        conv.last_message_from = "business"
        conv.is_unanswered = False
        conv.unanswered_since = None
        conv.unanswered_alert_sent_at = None
        session.commit()
        flash("Javob yuborildi.", "success")
    finally:
        session.close()

    return redirect(url_for("instagram_dm", c=conversation_id))


@app.route("/instagram-xabarlar/lid", methods=["POST"])
@login_required
@module_required("target")
def instagram_dm_to_lead():
    """DM suhbatini CRM lidiga aylantiradi (2026-09, foydalanuvchi so'rovi:
    "agar sifatli chiqsa... sotib olsa odam... shularni menga bo'lib
    berishini qilsa bo'ladimi"): menejer suhbat sahifasidagi "Lid sifatida
    saqlash" tugmasini bosganda, shu suhbat asosida yangi `Lead` yaratiladi
    (auto-duplikatsiyaning oldini olish uchun suhbat ALLAQACHON bog'langan
    bo'lsa, YANGI lid yaratilmaydi -- mavjud lidga qaytariladi) va
    `IgDmConversation.linked_lead_id` shu lidga ko'rsatiladi -- shu orqali
    "nechta DM sotib olishga aylandi" (CRM'da lid `status`i "sold"ga
    o'tganda) keyinchalik `ig_dm_analytics.py`da hisoblanadi. Reklama
    (`source_ad_id`) allaqachon `IgDmAdSource`da keshlangan bo'lsa, uning
    nomi lidning `ad_name` maydoniga ham yoziladi."""
    conversation_id = request.form.get("conversation_id", type=int)
    company = _current_company()
    if not conversation_id or company is None:
        flash("Suhbat topilmadi.", "error")
        return redirect(url_for("instagram_dm"))

    session = get_session()
    try:
        conv = session.get(IgDmConversation, conversation_id)
        if conv is None:
            flash("Bu suhbat topilmadi.", "error")
            return redirect(url_for("instagram_dm"))

        if conv.linked_lead_id:
            existing = session.get(Lead, conv.linked_lead_id)
            if existing is not None:
                flash("Bu suhbat allaqachon lid sifatida saqlangan.", "success")
                return redirect(url_for("lead_detail", lead_id=existing.id))

        ad_name = None
        if conv.source_ad_id:
            ad_source = session.query(IgDmAdSource).filter_by(ad_id=conv.source_ad_id).first()
            if ad_source:
                ad_name = ad_source.ad_name

        quality_label = {
            "hot": "Sifatli (AI bahosi: qizgin)",
            "warm": "O'rtacha (AI bahosi: iliq)",
            "cold": "Sifatsiz (AI bahosi: sovuq)",
        }.get(conv.ai_lead_quality)
        note_parts = [p for p in (quality_label, conv.ai_summary) if p]

        lead = Lead(
            company_id=conv.company_id or company.id,
            full_name=conv.customer_username or conv.customer_ig_id or "Instagram mijozi",
            ad_id=conv.source_ad_id, ad_name=ad_name,
            source="dm", status="new",
            quality_note="\n".join(note_parts) or None,
        )
        session.add(lead)
        session.flush()
        conv.linked_lead_id = lead.id
        session.commit()
        flash("Lid sifatida saqlandi.", "success")
        return redirect(url_for("lead_detail", lead_id=lead.id))
    finally:
        session.close()


@app.route("/instagram-xabarlar/issiq-lid", methods=["POST"])
@login_required
@module_required("target")
@admin_required
def instagram_dm_hot_leads():
    """PLAN 6-bosqich: kalit so'z bo'yicha issiq lid + ixtiyoriy avtojavob sozlamalari."""
    company = _current_company()
    if company is None:
        abort(404)
    data = ig_hot_leads.save_settings(
        company.id,
        enabled=request.form.get("enabled") == "1",
        keywords_text=request.form.get("keywords", ""),
        auto_reply=request.form.get("auto_reply") == "1",
        reply_text=request.form.get("reply_text", ""),
    )
    if request.form.get("auto_reply") == "1" and not data["auto_reply"]:
        flash(lang_module.translate("hot_leads.need_reply_text", g.lang), "error")
    else:
        flash(lang_module.translate("hot_leads.saved_on" if data["enabled"] else "hot_leads.saved_off", g.lang), "success")
    return redirect(url_for("instagram_dm"))


@app.route("/instagram-xabarlar/templates", methods=["POST"])
@login_required
@module_required("target")
def instagram_dm_templates():
    """Tayyor javob shablonlarini (2026-09, foydalanuvchi so'rovi: "tayor
    ozini shablonlarini yaratib olish mumkin bolsin") qo'shish/o'chirish --
    butun kompaniya uchun umumiy (har bir menejer bir xil ro'yxatni
    ko'radi/ishlatadi)."""
    company = _current_company()
    action = request.form.get("action")
    selected_id = request.form.get("c", type=int)

    if company is not None:
        session = get_session()
        try:
            if action == "add":
                title = (request.form.get("title") or "").strip()
                text = (request.form.get("text") or "").strip()
                if title and text:
                    max_order = session.query(CannedReply).count()
                    session.add(CannedReply(company_id=company.id, title=title, text=text, sort_order=max_order))
                    session.commit()
                    flash("Shablon qo'shildi.", "success")
                else:
                    flash("Shablon nomi va matni to'ldirilishi kerak.", "error")
            elif action == "delete":
                template_id = request.form.get("template_id", type=int)
                t = session.get(CannedReply, template_id) if template_id else None
                if t:
                    session.delete(t)
                    session.commit()
                    flash("Shablon o'chirildi.", "success")
        finally:
            session.close()

    return redirect(url_for("instagram_dm", c=selected_id) if selected_id else url_for("instagram_dm"))


# ---------------------------------------------------------------------------
# Meta Ads Autopilot (2026-09, foydalanuvchi so'rovi: "Replix ... Ads
# Manager'dagi har bir maydonni boshidan o'zi to'ldirmasligi kerak").
#
# Oqim: /avtopilot (ro'yxat) -> /avtopilot/yangi (kichik wizard: maqsad,
# byudjet, [hudud], muddat, mahsulot, media) -> AI to'liq Campaign -> Ad Set
# -> Ad rejasini tuzadi -> /avtopilot/<id> (Ads Manager'ga o'xshash
# ko'rib chiqish sahifasi: chapda daraxt, o'rtada forma, o'ngda "Replix AI"
# chat) -> uchta alohida tasdiq -> "Meta'ga nashr qilish" (hammasi PAUSED)
# -> alohida "Faollashtirish".
#
# Qat'iy qoidalar (web qatlamda ham): forma ham, chat ham BITTA kanonik
# holatni `autopilot_web.apply_and_persist_patch` quvuri orqali
# o'zgartiradi (allowlist -> validate -> tasdiqni bekor qilish -> audit);
# barcha yozuvchi amallar FAQAT admin; API xatolari o'zbekcha JSON
# {"error": ...}; Meta xatolari `meta_api.safe_error_message` orqali (token
# sizmaydi); boshqa kompaniya qoralamasi -- 404.
# Katta yordamchilar `autopilot_web.py`da (app.py shishmasin).
# ---------------------------------------------------------------------------

def _autopilot_admin_json():
    """Yozuvchi JSON endpoint'lar uchun: admin bo'lmasa 403 JSON, aks holda None."""
    if current_user.role != "admin":
        return jsonify({"error": "Bu amal faqat admin uchun. Menejer sifatida qoralamani faqat ko'rishingiz mumkin."}), 403
    return None


def _autopilot_manager_id() -> "int | None":
    try:
        return int(current_user.id)
    except (TypeError, ValueError):
        return None


def _autopilot_load_draft(session, draft_id: int, company):
    """Qoralamani yuklaydi -- tenant-filtr avtomatik (`_COMPANY_SCOPED_MODELS`),
    ustiga yana `company_id` tekshiruvi (belt and braces); topilmasa 404."""
    draft = session.get(db.CampaignDraft, draft_id)
    if draft is None or company is None or draft.company_id != company.id:
        abort(404)
    return draft


def _autopilot_payload(session, draft, company, assets=None, ctx=None) -> dict:
    assets = assets if assets is not None else autopilot_web.safe_meta_assets(company)
    ctx = ctx if ctx is not None else company_context_module.build_company_context(company, session)
    return autopilot_web.serialize_draft(
        draft, assets, ctx, session=session, company=company,
        media_url_builder=lambda mid: url_for("autopilot_media_file", media_id=mid),
        base_url=url_for("autopilot_review", draft_id=draft.id),
    )


def _autopilot_json_error(e: Exception, where: str):
    """Kutilmagan xato: log (stack bilan) + o'zbekcha JSON 500 (xom matn/token yo'q)."""
    logger.exception("Autopilot %s xatosi", where)
    return jsonify({"error": "Kutilmagan xatolik yuz berdi. Birozdan keyin qayta urinib ko'ring."}), 500


@app.route("/avtopilot")
@login_required
@module_required("target")
def autopilot_list():
    company = _current_company()
    session = get_session()
    try:
        rows = []
        if company is not None:
            drafts = (
                session.query(db.CampaignDraft)
                .filter(db.CampaignDraft.company_id == company.id)
                .order_by(db.CampaignDraft.updated_at.desc().nullslast(), db.CampaignDraft.id.desc())
                .limit(200)
                .all()
            )
            rows = [autopilot_web.list_row(d) for d in drafts]
        conn = autopilot_web.connection_status(company, None)
        return render_template("autopilot_list.html", drafts=rows, connection=conn)
    finally:
        session.close()


def _autopilot_create_ai_draft(session, company, ctx, assets, answers: dict, resolve_geo) -> "db.CampaignDraft":
    """AI reja -> yangi `CampaignDraft` (commit). `/avtopilot/yangi` wizard'i
    va Kreativ studiyadagi "Targetga ochish" (2026-09) BIR XIL yo'ldan
    o'tadi. `PlannerUnavailableError` / `DraftPatchError` chaqiruvchida."""
    result = ai_campaign_planner.plan_campaign(
        ctx, answers, meta_assets=assets, resolve_geo=resolve_geo,
        resolve_interests=autopilot_web.resolve_interests_factory(company),
    )
    state = result["state"]
    draft = db.CampaignDraft(
        company_id=company.id, created_by_manager_id=_autopilot_manager_id(),
        title=(state.get("campaign") or {}).get("name") or "Yangi kampaniya", source="AI", status="draft",
        objective=state.get("objective"), sync_status="local",
    )
    draft.set_state(state)
    draft.set_field_sources(result["field_sources"])
    draft.set_ai_plan(result["plan"])
    session.add(draft)
    session.flush()
    autopilot_web.log_event(session, draft, actor="ai", action="ai_generated_plan", scope="all",
                            details={"answers": {k: v for k, v in answers.items() if k != "media"}, "warnings": result["plan"].get("warnings"),
                                     "reasoning_summary": result["plan"].get("reasoning_summary")},
                            manager_id=_autopilot_manager_id())
    session.commit()
    return draft


def _autopilot_attach_creative(session, draft, asset, company, assets) -> "str | None":
    """Tayyor `CreativeAsset`ni qoralama mediasi qilib biriktiradi va
    `ad.media`ga tanlaydi (xuddi `POST /avtopilot/<id>/media/from-kreativ`).
    Qaytaradi: foydalanuvchiga ko'rsatiladigan xato matni yoki None
    (Meta'ga yuklash xatosi ham shu yerda -- qoralama baribir yaratiladi)."""
    try:
        row = autopilot_web.media_from_creative_asset(session, draft, asset, _autopilot_manager_id())
    except campaign_media.MediaError as e:
        return f"Kreativ biriktirilmadi: {e}"
    upload_err = autopilot_web.try_upload_to_meta(session, row, company)
    existing = autopilot_web.media_for_draft(session, draft)
    idx = next((m["index"] for m in existing if m["id"] == row.id), None)
    try:
        autopilot_web.apply_and_persist_patch(
            session, draft, autopilot_web.media_patch_for_row(row, idx), source="USER_OVERRIDDEN",
            manager_id=_autopilot_manager_id(), actor="user", action="media_selected",
            details={"media_id": row.id, "creative_asset_id": asset.id, "upload_error": upload_err, "source": "creative_studio"},
            company=company, assets=assets,
        )
    except campaign_draft.DraftPatchError as e:
        return f"Kreativ biriktirilmadi: {e}"
    return upload_err


def _carousel_card_headline(asset) -> str:
    """Karta sarlavhasi -- kartadagi birinchi mazmunli matn qatlami
    (hisoblagich "2/5" emas)."""
    try:
        for layer in asset.get_layers() or []:
            txt = (layer.get("text") or "").strip()
            if layer.get("type") == "text" and txt and not re.fullmatch(r"\d+\s*/\s*\d+", txt):
                return txt.replace("\n", " ")[:40]
    except Exception:  # noqa: BLE001
        pass
    return ""


def _autopilot_carousel_for_wizard(session, company, group) -> list:
    """`?carousel_group=` -- faqat o'z kompaniyasining TAYYOR karusel kartalari."""
    if not group or company is None:
        return []
    rows = creative_carousel.group_assets(session, company.id, str(group))
    rows = [r for r in rows if r.status == "ready" and r.final_storage_path]
    return rows if len(rows) >= 2 else []


def _autopilot_attach_carousel(session, draft, rows, company, assets) -> "str | None":
    """Karusel kartalarini qoralama mediasi qilib biriktiradi va
    `ad.media.carousel`ga yozadi (birinchi karta asosiy rasm ham)."""
    cards, errors = [], []
    for asset in rows[:10]:
        try:
            row = autopilot_web.media_from_creative_asset(session, draft, asset, _autopilot_manager_id())
        except campaign_media.MediaError as e:
            return f"Karusel biriktirilmadi: {e}"
        err = autopilot_web.try_upload_to_meta(session, row, company)
        if err:
            errors.append(err)
        cards.append({"media_id": row.id, "image_hash": row.meta_image_hash, "headline": _carousel_card_headline(asset)})
    first = cards[0]
    try:
        autopilot_web.apply_and_persist_patch(
            session, draft, {"scope": "ad", "changes": {"ad.media": {
                "media_id": first["media_id"], "image_hash": first["image_hash"], "video_id": None,
                "selected_variant": None, "carousel": cards,
            }}}, source="USER_OVERRIDDEN",
            manager_id=_autopilot_manager_id(), actor="user", action="media_selected",
            details={"carousel_cards": len(cards), "source": "creative_carousel", "upload_errors": errors[:3]},
            company=company, assets=assets,
        )
    except campaign_draft.DraftPatchError as e:
        return f"Karusel biriktirilmadi: {e}"
    return errors[0] if errors else None


def _autopilot_creative_for_wizard(session, company, raw_id) -> "db.CreativeAsset | None":
    """`?creative_asset_id=` -- faqat o'z kompaniyasining TAYYOR kreativi."""
    try:
        asset_id = int(raw_id)
    except (TypeError, ValueError):
        return None
    asset = session.get(db.CreativeAsset, asset_id)
    if asset is None or company is None or asset.company_id != company.id or asset.status != "ready" or not asset.final_storage_path:
        return None
    return asset


@app.route("/avtopilot/yangi", methods=["GET", "POST"])
@login_required
@module_required("target")
def autopilot_new():
    """Wizard: `ai_campaign_planner.missing_questions()` qaysi savollar
    HALI kerakligini aytadi (maqsad + byudjet har doim; hudud faqat
    profilda standart hudud bo'lmasa). POST -> AI reja -> qoralama ->
    ko'rib chiqish sahifasiga yo'naltirish."""
    company = _current_company()
    if company is None:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("dashboard"))
    session = get_session()
    try:
        ctx = company_context_module.build_company_context(company, session)
        assets = autopilot_web.safe_meta_assets(company)
        conn = autopilot_web.connection_status(company, assets)
        questions = ai_campaign_planner.missing_questions(ctx, {})
        question_keys = [q["key"] for q in questions]
        objectives = [{"value": o, "label": campaign_draft.OBJECTIVE_LABELS[o], "meta": campaign_draft.OBJECTIVE_META[o]} for o in campaign_draft.OBJECTIVES]
        form = {"objective": "MESSAGES", "budget": "", "location": ctx.get("default_location") or "", "location_key": "", "location_type": "",
                "duration_days": str(ai_campaign_planner.DEFAULT_DURATION_DAYS), "product_focus": ""}
        # 2026-09, Kreativ studiya "Targetga ochish": tayyor kreativ media
        # sifatida biriktiriladi (fayl yuklash o'rniga), maydonlar oldindan
        # to'ldirilgan bo'lishi mumkin (`?objective=&budget=&product_focus=`).
        carousel_rows = _autopilot_carousel_for_wizard(session, company, request.values.get("carousel_group"))
        creative_asset = carousel_rows[0] if carousel_rows else _autopilot_creative_for_wizard(session, company, request.values.get("creative_asset_id"))
        creative_info = None
        if creative_asset is not None:
            creative_info = {"id": creative_asset.id, "title": creative_asset.title or f"Kreativ #{creative_asset.id}",
                             "thumbnail_url": url_for("creative_image_file", asset_id=creative_asset.id),
                             "editor_url": url_for("creative_editor", asset_id=creative_asset.id)}
            if carousel_rows:
                creative_info.update({
                    "title": f"Karusel — {len(carousel_rows)} karta (reklama pauzada chiqadi)",
                    "editor_url": url_for("creative_carousel_view", group=request.values.get("carousel_group")),
                    "carousel_group": request.values.get("carousel_group"), "carousel_count": len(carousel_rows),
                })
        if request.method == "GET":
            for key in ("objective", "budget", "product_focus"):
                v = (request.args.get(key) or "").strip()
                if v and (key != "objective" or v.upper() in campaign_draft.OBJECTIVE_META):
                    form[key] = v.upper() if key == "objective" else v
        tpl_kwargs = {"creative": creative_info}

        if request.method == "POST":
            if current_user.role != "admin":
                flash("Yangi kampaniya tuzish faqat admin uchun.", "error")
                return redirect(url_for("autopilot_list"))
            for key in form:
                value = (request.form.get(key) or "").strip()
                # Maqsad/muddat bo'sh kelsa standart qoladi; qolganlari aynan kelganidek
                form[key] = (value or form[key]) if key in ("objective", "duration_days") else value
            answers = {
                "objective": form["objective"], "budget": form["budget"],
                "duration_days": form["duration_days"] or ai_campaign_planner.DEFAULT_DURATION_DAYS,
                "product_focus": form["product_focus"] or None, "currency": conn.get("currency"),
            }
            location_name = (request.form.get("location") or "").strip()
            if location_name:
                answers["locations"] = [location_name]
            media_file = request.files.get("media")
            if carousel_rows:
                answers["media"] = f"karusel ({len(carousel_rows)} karta, Kreativ studiya)"
                media_file = None
            elif creative_asset is not None:
                answers["media"] = f"rasm (Kreativ studiya #{creative_asset.id})"
                media_file = None
            elif media_file is not None and media_file.filename:
                answers["media"] = f"{'video' if (media_file.content_type or '').startswith('video') else 'rasm'} ({media_file.filename})"
            still_missing = ai_campaign_planner.missing_questions(ctx, answers)
            if still_missing:
                flash("To'ldiring: " + "; ".join(q["question"] for q in still_missing), "error")
                return render_template("autopilot_new.html", questions=questions, question_keys=question_keys, objectives=objectives,
                                       form=form, connection=conn, ctx=ctx, **tpl_kwargs), 400

            # Typeahead'dan tanlangan hudud (key bilan) -- Meta'ni qayta so'ramasdan shu key ishlatiladi
            base_geo = autopilot_web.resolve_geo_factory(company)
            chosen_key = (request.form.get("location_key") or "").strip()
            chosen_type = (request.form.get("location_type") or "city").strip()

            def resolve_geo(name):
                if chosen_key and location_name and name.strip().lower() == location_name.lower():
                    return {"key": chosen_key, "name": location_name, "type": chosen_type}
                return base_geo(name)

            try:
                draft = _autopilot_create_ai_draft(session, company, ctx, assets, answers, resolve_geo)
            except ai_campaign_planner.PlannerUnavailableError as e:
                flash(str(e), "error")
                return render_template("autopilot_new.html", questions=questions, question_keys=question_keys, objectives=objectives,
                                       form=form, connection=conn, ctx=ctx, **tpl_kwargs), 503
            except campaign_draft.DraftPatchError as e:
                flash(str(e), "error")
                return render_template("autopilot_new.html", questions=questions, question_keys=question_keys, objectives=objectives,
                                       form=form, connection=conn, ctx=ctx, **tpl_kwargs), 400

            if carousel_rows:
                err = _autopilot_attach_carousel(session, draft, carousel_rows, company, assets)
                if err:
                    flash(err, "error")
            elif creative_asset is not None:
                err = _autopilot_attach_creative(session, draft, creative_asset, company, assets)
                if err:
                    flash(err, "error")
            elif media_file is not None and media_file.filename:
                try:
                    row = campaign_media.save_uploaded_media(session, company.id, draft.id, media_file, media_file.filename, media_file.content_type)
                    upload_err = autopilot_web.try_upload_to_meta(session, row, company)
                    autopilot_web.apply_and_persist_patch(
                        session, draft, autopilot_web.media_patch_for_row(row, 0), source="USER_OVERRIDDEN",
                        manager_id=_autopilot_manager_id(), actor="user", action="media_added",
                        details={"media_id": row.id, "upload_error": upload_err}, company=company, assets=assets,
                    )
                    if upload_err:
                        flash(upload_err, "error")
                except campaign_media.MediaError as e:
                    flash(f"Media saqlanmadi: {e}", "error")
                except campaign_draft.DraftPatchError as e:
                    flash(f"Media biriktirilmadi: {e}", "error")
            flash("AI reja tuzdi -- endi har bir darajani ko'rib chiqing va tasdiqlang.", "success")
            return redirect(url_for("autopilot_review", draft_id=draft.id))

        return render_template("autopilot_new.html", questions=questions, question_keys=question_keys, objectives=objectives,
                               form=form, connection=conn, ctx=ctx, **tpl_kwargs)
    finally:
        session.close()


@app.route("/avtopilot/import", methods=["GET", "POST"])
@login_required
@module_required("target")
def autopilot_import():
    """Meta'dagi mavjud kampaniyani tanlab qoralamaga aylantirish (barcha
    maydonlar "Meta" belgisi bilan, sync_status=synced)."""
    company = _current_company()
    token = company.get_meta_access_token() if company is not None else None
    if company is None or not token or not company.meta_ad_account_id:
        flash("Import uchun Meta reklama hisobi ulangan bo'lishi kerak.", "error")
        return redirect(url_for("autopilot_list"))
    if request.method == "POST":
        if current_user.role != "admin":
            flash("Import faqat admin uchun.", "error")
            return redirect(url_for("autopilot_list"))
        campaign_id = (request.form.get("campaign_id") or "").strip()
        if not campaign_id:
            flash("Kampaniya tanlanmadi.", "error")
            return redirect(url_for("autopilot_import"))
        session = get_session()
        try:
            draft = meta_publish.import_campaign(session, company, campaign_id, manager_id=_autopilot_manager_id())
            flash("Kampaniya Meta'dan import qilindi.", "success")
            return redirect(url_for("autopilot_review", draft_id=draft.id))
        except meta_publish.PublishError as e:
            flash(e.friendly, "error")
            return redirect(url_for("autopilot_import"))
        except Exception:
            logger.exception("Autopilot import xatosi")
            flash("Import qilib bo'lmadi -- birozdan keyin qayta urinib ko'ring.", "error")
            return redirect(url_for("autopilot_import"))
        finally:
            session.close()
    campaigns, error = [], None
    try:
        campaigns = meta_api.list_ad_account_campaigns(company.meta_ad_account_id, access_token=token, limit=100)
    except Exception as e:  # noqa: BLE001
        error = meta_api.safe_error_message(e)
        logger.warning("Autopilot import ro'yxati olinmadi: %s", error)
    return render_template("autopilot_import.html", campaigns=campaigns, error=error)


@app.route("/avtopilot/<int:draft_id>")
@login_required
@module_required("target")
def autopilot_review(draft_id: int):
    company = _current_company()
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        payload = _autopilot_payload(session, draft, company)
        return render_template("autopilot_review.html", draft_json=payload, draft=payload)
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/patch", methods=["POST"])
@login_required
@module_required("target")
def autopilot_patch(draft_id: int):
    """Qo'lda tahrir: {"scope": "campaign|adset|ad|objective", "changes": {path: value}}."""
    denied = _autopilot_admin_json()
    if denied:
        return denied
    company = _current_company()
    data = request.get_json(silent=True) or {}
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        if draft.status in ("publishing", "archived"):
            return jsonify({"error": "Bu qoralamani hozir tahrirlab bo'lmaydi (nashr jarayonida yoki arxivda)."}), 400
        assets = autopilot_web.safe_meta_assets(company)
        try:
            result = autopilot_web.apply_and_persist_patch(
                session, draft, {"scope": data.get("scope"), "changes": data.get("changes")}, source="USER_OVERRIDDEN",
                manager_id=_autopilot_manager_id(), actor="user", action="user_edit", company=company, assets=assets,
            )
        except campaign_draft.DraftPatchError as e:
            return jsonify({"error": str(e)}), 400
        return jsonify({"ok": True, "changed_paths": result["changed_paths"], "reset_scopes": result["reset_scopes"],
                        "draft": _autopilot_payload(session, draft, company, assets)})
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "patch")
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/save-draft", methods=["POST"])
@login_required
@module_required("target")
def autopilot_save_draft(draft_id: int):
    """"Qoralama sifatida saqlash" tugmasi (2026-09, foydalanuvchi so'rovi:
    kampaniyani to'liq tekshiruv/nashrdan o'tkazmasdan, ANIQ "saqlandi" deb
    bilish imkoni kerak). Har bir forma/chat tahriri ALLAQACHON darhol
    saqlanadi (`autopilot_web.apply_and_persist_patch` har chaqiruvda
    `session.commit()` qiladi) -- shuning uchun bu marshrut hech qanday
    validatsiya yoki tasdiqni TALAB QILMAYDI va yangi patch qabul qilmaydi;
    u shunchaki joriy (allaqachon saqlangan) holatni ANIQ tasdiqlaydi --
    `updated_at`ni yangilaydi (ro'yxatda yuqoriga chiqadi) va audit-jurnalga
    foydalanuvchi ONGLI RAVISHDA saqlaganini yozadi (avtomatik fon-saqlashdan
    farqli o'laroq)."""
    denied = _autopilot_admin_json()
    if denied:
        return denied
    company = _current_company()
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        draft.updated_at = dt.datetime.utcnow()
        autopilot_web.log_event(session, draft, actor="user", action="draft_saved", scope=None, details={}, manager_id=_autopilot_manager_id())
        session.commit()
        assets = autopilot_web.safe_meta_assets(company)
        return jsonify({"ok": True, "draft": _autopilot_payload(session, draft, company, assets)})
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "save-draft")
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/ai-edit", methods=["POST"])
@login_required
@module_required("target")
def autopilot_ai_edit(draft_id: int):
    """"Replix AI" chat paneli: tabiiy tildagi buyruq -> `chat_edit` ->
    patch (QO'LLANMAGAN) -> xuddi qo'lda tahrir kabi yagona quvur."""
    denied = _autopilot_admin_json()
    if denied:
        return denied
    company = _current_company()
    data = request.get_json(silent=True) or {}
    message = (data.get("message") or "").strip()[:2000]
    if not message:
        return jsonify({"error": "Buyruq bo'sh."}), 400
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        if draft.status in ("publishing", "archived"):
            return jsonify({"error": "Bu qoralamani hozir tahrirlab bo'lmaydi (nashr jarayonida yoki arxivda)."}), 400
        ctx = company_context_module.build_company_context(company, session)
        assets = autopilot_web.safe_meta_assets(company)
        try:
            result = ai_campaign_planner.chat_edit(
                ctx, draft.get_state(), message,
                resolve_geo=autopilot_web.resolve_geo_factory(company),
                resolve_interests=autopilot_web.resolve_interests_factory(company),
            )
        except ai_campaign_planner.PlannerUnavailableError as e:
            return jsonify({"error": str(e), "reply": str(e), "applied": False, "clarify": False}), 503
        applied = False
        reset = []
        changed = []
        reply = result.get("reply") or ""
        warnings = list(result.get("warnings") or [])
        if result.get("patch"):
            try:
                applied_info = autopilot_web.apply_and_persist_patch(
                    session, draft, result["patch"], source="USER_OVERRIDDEN", manager_id=_autopilot_manager_id(),
                    actor="ai", action="ai_edit", details={"message": message, "patch": result["patch"], "warnings": warnings},
                    company=company, assets=assets,
                )
                applied = True
                reset = applied_info["reset_scopes"]
                changed = applied_info["changed_paths"]
            except campaign_draft.DraftPatchError as e:
                reply = f"Buyruqni qo'llab bo'lmadi: {e}"
                autopilot_web.log_event(session, draft, actor="ai", action="ai_edit_rejected", scope=result["patch"].get("scope"),
                                        details={"message": message, "patch": result["patch"], "error": str(e)}, manager_id=_autopilot_manager_id())
                session.commit()
        # 2026-09 bugfix ("ikkita ad set qilib ber ..." -> AI oldin
        # "alohida so'rashni iltimos qiling" deb rad etardi): bitta
        # xabarda bir nechta ad set (auditoriya) so'ralganda, birinchisi
        # yuqorida joriy qoralamaga qo'llandi -- QOLGAN har biri uchun
        # joriy qoralamaning NUSXASI (yangi `CampaignDraft`) shu turgan
        # so'rov (turn) ICHIDA yaratiladi va o'sha auditoriya patch'i
        # darhol qo'llanadi -- foydalanuvchi ikkinchi marta yozishi shart
        # emas (`ai_campaign_planner.chat_edit`ning `extra_ad_sets`i).
        extra_drafts = []
        for extra in result.get("extra_ad_sets") or []:
            try:
                new_draft = autopilot_web.duplicate_draft_for_new_adset(
                    session, draft, label=extra.get("label"), manager_id=_autopilot_manager_id(),
                )
                if extra.get("patch"):
                    autopilot_web.apply_and_persist_patch(
                        session, new_draft, extra["patch"], source="USER_OVERRIDDEN", manager_id=_autopilot_manager_id(),
                        actor="ai", action="ai_edit", details={"message": message, "patch": extra["patch"], "duplicated_from_draft_id": draft.id},
                        company=company, assets=assets,
                    )
                extra_drafts.append({
                    "id": new_draft.id, "title": new_draft.title,
                    "label": extra.get("label"), "url": url_for("autopilot_review", draft_id=new_draft.id),
                })
            except campaign_draft.DraftPatchError as e:
                warnings.append(f"Qo'shimcha ad set ({extra.get('label') or '?'}) yaratildi, lekin auditoriyasi qo'llanmadi: {e}")
        if extra_drafts:
            links = "; ".join(f"{d['title']} — {d['url']}" for d in extra_drafts)
            reply = (reply.rstrip() + " ") if reply else ""
            reply += f"Yana {len(extra_drafts)} ta ad set alohida qoralama sifatida yaratildi (ular alohida ko'rib chiqiladi/tasdiqlanadi): {links}"
        return jsonify({"reply": reply, "applied": applied, "clarify": bool(result.get("clarify")), "warnings": warnings,
                        "changed_paths": changed, "reset_scopes": reset, "extra_drafts": extra_drafts,
                        "draft": _autopilot_payload(session, draft, company, assets, ctx)})
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "ai-edit")
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/regenerate-copy", methods=["POST"])
@login_required
@module_required("target")
def autopilot_regenerate_copy(draft_id: int):
    """"Qayta yoz" tugmasi: {"field": primary_text|headline|description|messages|lead_form}."""
    denied = _autopilot_admin_json()
    if denied:
        return denied
    company = _current_company()
    data = request.get_json(silent=True) or {}
    message = autopilot_web.regenerate_message((data.get("field") or "").strip())
    if not message:
        return jsonify({"error": "Noma'lum maydon. Variantlar: primary_text, headline, description, messages, lead_form."}), 400
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        ctx = company_context_module.build_company_context(company, session)
        assets = autopilot_web.safe_meta_assets(company)
        try:
            result = ai_campaign_planner.chat_edit(
                ctx, draft.get_state(), message,
                resolve_geo=autopilot_web.resolve_geo_factory(company),
                resolve_interests=autopilot_web.resolve_interests_factory(company),
            )
        except ai_campaign_planner.PlannerUnavailableError as e:
            return jsonify({"error": str(e)}), 503
        if not result.get("patch"):
            return jsonify({"error": result.get("reply") or "AI yangi variant bera olmadi."}), 400
        try:
            autopilot_web.apply_and_persist_patch(
                session, draft, result["patch"], source="AI_RECOMMENDED", manager_id=_autopilot_manager_id(), actor="ai",
                action="ai_regenerate_copy", details={"field": data.get("field"), "patch": result["patch"]}, company=company, assets=assets,
            )
        except campaign_draft.DraftPatchError as e:
            return jsonify({"error": str(e)}), 400
        return jsonify({"reply": result.get("reply"), "draft": _autopilot_payload(session, draft, company, assets, ctx)})
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "regenerate-copy")
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/replan", methods=["POST"])
@login_required
@module_required("target")
def autopilot_replan(draft_id: int):
    """AI rejani qaytadan tuzadi; foydalanuvchi qo'lda o'zgartirgan
    maydonlar SAQLANADI (`replan_preserving_overrides`); tasdiqlar bekor."""
    denied = _autopilot_admin_json()
    if denied:
        return denied
    company = _current_company()
    data = request.get_json(silent=True) or {}
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        if draft.status in ("publishing", "archived"):
            return jsonify({"error": "Bu qoralamani hozir qayta rejalashtirib bo'lmaydi."}), 400
        old_state = draft.get_state()
        old_sources = draft.get_field_sources()
        adset = old_state.get("adset") or {}
        geo = ((adset.get("targeting") or {}).get("geo_locations") or {})
        loc_names = [c.get("name") or c.get("key") for c in (geo.get("cities") or []) + (geo.get("regions") or [])] + list(geo.get("countries") or [])
        answers = {
            "objective": old_state.get("objective"), "budget": adset.get("daily_budget") or adset.get("lifetime_budget"),
            "duration_days": adset.get("duration_days") or ai_campaign_planner.DEFAULT_DURATION_DAYS,
            "product_focus": (data.get("product_focus") or "").strip() or None, "currency": adset.get("currency"),
            "locations": [n for n in loc_names if n],
        }
        ctx = company_context_module.build_company_context(company, session)
        assets = autopilot_web.safe_meta_assets(company)
        try:
            result = ai_campaign_planner.plan_campaign(
                ctx, answers, meta_assets=assets, resolve_geo=autopilot_web.resolve_geo_factory(company),
                resolve_interests=autopilot_web.resolve_interests_factory(company),
            )
        except ai_campaign_planner.PlannerUnavailableError as e:
            return jsonify({"error": str(e)}), 503
        except campaign_draft.DraftPatchError as e:
            return jsonify({"error": str(e)}), 400
        merged = ai_campaign_planner.replan_preserving_overrides(old_state, old_sources, result["state"])
        # Media foydalanuvchiniki -- yangi reja uni yo'qotmasin
        merged["ad"]["media"] = (old_state.get("ad") or {}).get("media") or merged["ad"]["media"]
        sources = dict(result["field_sources"])
        for path, src in old_sources.items():
            if src == "USER_OVERRIDDEN":
                sources[path] = src
        for p in ("ad.media.media_id", "ad.media.image_hash", "ad.media.video_id", "ad.media.selected_variant"):
            if old_sources.get(p):
                sources[p] = old_sources[p]
        draft.set_state(merged)
        draft.set_field_sources(sources)
        draft.set_ai_plan(result["plan"])
        draft.campaign_approved = draft.adset_approved = draft.ad_approved = False
        draft.title = (merged.get("campaign") or {}).get("name") or draft.title
        draft.updated_at = dt.datetime.utcnow()
        if draft.meta_campaign_id:
            draft.sync_status = "local_changes"
        autopilot_web.log_event(session, draft, actor="ai", action="ai_replan", scope="all",
                                details={"preserved": [p for p, s in old_sources.items() if s == "USER_OVERRIDDEN"], "warnings": result["plan"].get("warnings")},
                                manager_id=_autopilot_manager_id())
        session.commit()
        return jsonify({"ok": True, "draft": _autopilot_payload(session, draft, company, assets, ctx)})
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "replan")
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/target-analiz", methods=["POST"])
@login_required
@module_required("target")
def autopilot_target_analiz(draft_id: int):
    """"Target Analizi": jonli (Meta'ga chiqarilgan) kampaniyani haqiqiy
    Meta statistikasi + CRM lid sifati + o'rnatilgan yaxshi amaliyotlarga
    solishtirib diagnostika qiladi. FAQAT o'qiydi -- hech narsani
    o'zgartirmaydi/qo'llamaydi (buning uchun alohida, ANIQ tasdiq talab
    qiladigan `/target-analiz/qollash` marshruti bor)."""
    denied = _autopilot_admin_json()
    if denied:
        return denied
    company = _current_company()
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        if not draft.meta_campaign_id:
            return jsonify({"error": "Target Analizi faqat Meta'ga chiqarilgan (jonli) kampaniyalar uchun ishlaydi."}), 400
        ctx = company_context_module.build_company_context(company, session)
        try:
            result = target_analysis.run_diagnosis(
                session, draft, company, ctx,
                resolve_geo=autopilot_web.resolve_geo_factory(company),
                resolve_interests=autopilot_web.resolve_interests_factory(company),
            )
        except target_analysis.AnalysisUnavailableError as e:
            return jsonify({"error": str(e)}), 503
        autopilot_web.log_event(
            session, draft, actor="ai", action="target_analysis_run", scope=None,
            details={"sufficient": result["sufficient"], "reason": result.get("reason"),
                     "issue_count": len(result.get("issues") or []), "change_count": len(result.get("changes") or []),
                     "dropped_paths": result.get("dropped_paths") or []},
            manager_id=_autopilot_manager_id(),
        )
        session.commit()
        return jsonify({"result": result})
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "target-analiz")
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/target-analiz/qollash", methods=["POST"])
@login_required
@module_required("target")
def autopilot_target_analiz_apply(draft_id: int):
    """Foydalanuvchi checkbox bilan ALOHIDA-ALOHIDA tasdiqlagan o'zgarish-
    larnigina qo'llaydi -- {"changes": [{"path": str, "value": ...}, ...]}
    (Target Analizi javobidan tanlangan qism, boshqa hech narsa). Har bir
    yo'l QAYTA `is_allowed_path()` bilan tekshiriladi (klientdan kelgan
    hech narsaga ishonilmaydi) -- `campaign_draft.apply_patch()` (scope
    bo'yicha, chat-tahrir bilan bir xil `autopilot_web.apply_and_persist_
    patch()` quvuri) orqali qo'llanadi, so'ng `meta_publish.
    push_updates_to_meta()` bilan JONLI Meta kampaniyasiga yuboriladi."""
    denied = _autopilot_admin_json()
    if denied:
        return denied
    company = _current_company()
    data = request.get_json(silent=True) or {}
    approved = data.get("changes")
    if not isinstance(approved, list) or not approved:
        return jsonify({"error": "Tanlangan o'zgarish yo'q."}), 400
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        if draft.status in ("publishing", "archived"):
            return jsonify({"error": "Bu qoralamani hozir tahrirlab bo'lmaydi (nashr jarayonida yoki arxivda)."}), 400
        if not draft.meta_campaign_id:
            return jsonify({"error": "Target Analizi faqat Meta'ga chiqarilgan (jonli) kampaniyalar uchun ishlaydi."}), 400
        assets = autopilot_web.safe_meta_assets(company)

        # Faqat ruxsat etilgan yo'llarni, DARAJA (scope) bo'yicha guruhlab
        # olamiz -- `campaign_draft.apply_patch()` bitta chaqiruvda faqat
        # BITTA scope qabul qiladi (masalan byudjet -- adset, sarlavha --
        # ad bo'lishi mumkin, ikkalasi ham tanlangan bo'lishi mumkin).
        by_scope: dict = {}
        skipped = []
        for item in approved:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or "").strip()
            if not campaign_draft.is_allowed_path(path):
                if path:
                    skipped.append(path)
                continue
            scope = campaign_draft.scope_of_path(path)
            by_scope.setdefault(scope, {})[path] = item.get("value")
        if not by_scope:
            return jsonify({"error": "Tanlangan o'zgarishlarning birortasi ham qo'llab bo'lmaydi.", "skipped": skipped}), 400

        all_changed: list[str] = []
        for scope, changes in by_scope.items():
            try:
                applied_info = autopilot_web.apply_and_persist_patch(
                    session, draft, {"scope": scope, "changes": changes}, source="USER_OVERRIDDEN",
                    manager_id=_autopilot_manager_id(), actor="user", action="target_analysis_applied",
                    details={"changes": changes, "origin": "target_analiz"}, company=company, assets=assets,
                )
            except campaign_draft.DraftPatchError as e:
                return jsonify({"error": str(e)}), 400
            all_changed.extend(applied_info["changed_paths"])

        try:
            push_result = meta_publish.push_updates_to_meta(session, draft, company, all_changed, manager_id=_autopilot_manager_id())
        except meta_publish.PublishError as e:
            return jsonify({
                "error": e.friendly, "step": e.step, "changed_paths": all_changed, "skipped": skipped,
                "draft": _autopilot_payload(session, draft, company, assets),
            }), 400

        return jsonify({"ok": True, "changed_paths": all_changed, "skipped": skipped, "push": push_result,
                        "draft": _autopilot_payload(session, draft, company, assets)})
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "target-analiz-qollash")
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/approve", methods=["POST"])
@login_required
@module_required("target")
def autopilot_approve(draft_id: int):
    """{"scope": "campaign|adset|ad"} -- shu darajada tekshiruv xatosi bo'lmasa tasdiqlaydi."""
    denied = _autopilot_admin_json()
    if denied:
        return denied
    company = _current_company()
    data = request.get_json(silent=True) or {}
    scope = (data.get("scope") or "").strip().lower()
    if scope not in ("campaign", "adset", "ad"):
        return jsonify({"error": "Daraja noto'g'ri (campaign, adset yoki ad)."}), 400
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        assets = autopilot_web.safe_meta_assets(company)
        errors = [e for e in campaign_draft.validate_state(draft.get_state(), company=company, meta_assets=assets) if e["scope"] == scope]
        if errors:
            return jsonify({"error": "Tasdiqlashdan oldin xatolarni tuzating: " + "; ".join(e["message"] for e in errors), "errors": errors}), 400
        setattr(draft, f"{scope}_approved", True)
        draft.updated_at = dt.datetime.utcnow()
        autopilot_web.log_event(session, draft, actor="user", action=f"approve_{scope}", scope=scope, details={}, manager_id=_autopilot_manager_id())
        session.commit()
        return jsonify({"ok": True, "draft": _autopilot_payload(session, draft, company, assets)})
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "approve")
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/launch-status", methods=["POST"])
@login_required
@module_required("target")
def autopilot_launch_status(draft_id: int):
    """{"active": true|false} -- nashr qilinganda kampaniya darhol ACTIVE
    (standart, 2026-09) yoki PAUSED holatda yaratilsinmi, shuni tanlaydi.
    Faqat hali nashr qilinmagan (yoki qayta nashr kutilayotgan) qoralama
    uchun ma'noli -- lekin cheklov qo'yilmaydi (publish vaqtida joriy
    qiymat o'qiladi)."""
    denied = _autopilot_admin_json()
    if denied:
        return denied
    company = _current_company()
    data = request.get_json(silent=True) or {}
    if "active" not in data:
        return jsonify({"error": "'active' (true/false) kerak."}), 400
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        draft.launch_active = bool(data.get("active"))
        draft.updated_at = dt.datetime.utcnow()
        autopilot_web.log_event(session, draft, actor="user", action="launch_status_changed", scope=None, details={"active": draft.launch_active}, manager_id=_autopilot_manager_id())
        session.commit()
        assets = autopilot_web.safe_meta_assets(company)
        return jsonify({"ok": True, "draft": _autopilot_payload(session, draft, company, assets)})
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "launch_status")
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/media", methods=["POST"])
@login_required
@module_required("target")
def autopilot_media_upload(draft_id: int):
    """Rasm/video yuklash (multipart `file`). Birinchi media yoki `select=1`
    bo'lsa `ad.media` shu faylga o'rnatiladi; Meta'ga yuklash urinib
    ko'riladi (xato bo'lsa fayl lokal qoladi, xabar qaytadi)."""
    denied = _autopilot_admin_json()
    if denied:
        return denied
    company = _current_company()
    f = request.files.get("file")
    if f is None or not f.filename:
        return jsonify({"error": "Fayl tanlanmagan."}), 400
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        assets = autopilot_web.safe_meta_assets(company)
        try:
            row = campaign_media.save_uploaded_media(session, company.id, draft.id, f, f.filename, f.content_type)
        except campaign_media.MediaError as e:
            return jsonify({"error": str(e)}), 400
        upload_err = autopilot_web.try_upload_to_meta(session, row, company)
        current = ((draft.get_state().get("ad") or {}).get("media") or {})
        first = not (current.get("media_id") or current.get("image_hash") or current.get("video_id"))
        if first or request.form.get("select") == "1":
            existing = autopilot_web.media_for_draft(session, draft)
            idx = next((m["index"] for m in existing if m["id"] == row.id), None)
            try:
                autopilot_web.apply_and_persist_patch(
                    session, draft, autopilot_web.media_patch_for_row(row, idx), source="USER_OVERRIDDEN",
                    manager_id=_autopilot_manager_id(), actor="user", action="media_added",
                    details={"media_id": row.id, "kind": row.kind, "upload_error": upload_err}, company=company, assets=assets,
                )
            except campaign_draft.DraftPatchError as e:
                return jsonify({"error": str(e)}), 400
        else:
            autopilot_web.log_event(session, draft, actor="user", action="media_added", scope="ad",
                                    details={"media_id": row.id, "kind": row.kind, "upload_error": upload_err}, manager_id=_autopilot_manager_id())
            session.commit()
        return jsonify({"ok": True, "media_id": row.id, "upload_error": upload_err, "draft": _autopilot_payload(session, draft, company, assets)})
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "media")
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/media/<int:media_id>/select", methods=["POST"])
@login_required
@module_required("target")
def autopilot_media_select(draft_id: int, media_id: int):
    """"N-rasmni tanla" -- `ad.media`ni shu qatorga o'rnatadi (USER_OVERRIDDEN)."""
    denied = _autopilot_admin_json()
    if denied:
        return denied
    company = _current_company()
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        row = session.get(db.CampaignDraftMedia, media_id)
        if row is None or row.draft_id != draft.id or row.company_id != company.id:
            return jsonify({"error": "Media topilmadi."}), 404
        assets = autopilot_web.safe_meta_assets(company)
        upload_err = None
        if not (row.meta_image_hash or row.meta_video_id):
            upload_err = autopilot_web.try_upload_to_meta(session, row, company)
        existing = autopilot_web.media_for_draft(session, draft)
        idx = next((m["index"] for m in existing if m["id"] == row.id), None)
        try:
            autopilot_web.apply_and_persist_patch(
                session, draft, autopilot_web.media_patch_for_row(row, idx), source="USER_OVERRIDDEN",
                manager_id=_autopilot_manager_id(), actor="user", action="media_selected",
                details={"media_id": row.id, "upload_error": upload_err}, company=company, assets=assets,
            )
        except campaign_draft.DraftPatchError as e:
            return jsonify({"error": str(e)}), 400
        return jsonify({"ok": True, "upload_error": upload_err, "draft": _autopilot_payload(session, draft, company, assets)})
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "media-select")
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/media/<int:media_id>/ochirish", methods=["POST"])
@login_required
@module_required("target")
def autopilot_media_delete(draft_id: int, media_id: int):
    """2026-09, foydalanuvchi so'rovi: yuklangan rasm/videoni o'chirish
    imkoni bo'lsin. Diskdagi faylni ham, DB qatorini ham o'chiradi; agar
    shu media `ad.media`da TANLANGAN bo'lsa -- media tanlovini tozalaydi
    (Meta'da allaqachon yaratilgan reklama/kreativga tegmaydi, faqat
    qoralama holatiga)."""
    denied = _autopilot_admin_json()
    if denied:
        return denied
    company = _current_company()
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        row = session.get(db.CampaignDraftMedia, media_id)
        if row is None or row.draft_id != draft.id or row.company_id != company.id:
            return jsonify({"error": "Media topilmadi."}), 404
        state = draft.get_state()
        was_selected = str((state.get("ad") or {}).get("media", {}).get("media_id") or "") == str(row.id)
        # Lokal fayl VA R2'dagi nusxasi (sozlangan bo'lsa) -- ikkalasi ham
        # eng yaxshi urinish, xato bo'lsa DB tozalashga to'sqinlik qilmaydi.
        campaign_media.delete_media_file(row)
        session.delete(row)
        if was_selected:
            state["ad"]["media"] = {"media_id": None, "image_hash": None, "video_id": None, "selected_variant": None}
            draft.set_state(state)
            draft.updated_at = dt.datetime.utcnow()
        autopilot_web.log_event(session, draft, actor="user", action="media_deleted", scope="ad", details={"media_id": media_id}, manager_id=_autopilot_manager_id())
        session.commit()
        assets = autopilot_web.safe_meta_assets(company)
        return jsonify({"ok": True, "draft": _autopilot_payload(session, draft, company, assets)})
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "media-delete")
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/media/from-kreativ", methods=["POST"])
@login_required
@module_required("target")
def autopilot_media_from_creative(draft_id: int):
    """2026-09, Kreativ studiya: tayyor kreativni (JSON {"creative_asset_id"})
    shu qoralama mediasi qilib qo'shadi va `ad.media`ga tanlaydi -- xuddi
    qo'lda yuklash + tanlash kabi (Meta'ga yuklash urinib ko'riladi)."""
    denied = _autopilot_admin_json()
    if denied:
        return denied
    company = _current_company()
    body = request.get_json(silent=True) or {}
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        try:
            asset_id = int(body.get("creative_asset_id"))
        except (TypeError, ValueError):
            return jsonify({"error": "Kreativ tanlanmagan."}), 400
        asset = session.get(db.CreativeAsset, asset_id)
        if asset is None or asset.company_id != company.id:
            return jsonify({"error": "Kreativ topilmadi."}), 404
        assets = autopilot_web.safe_meta_assets(company)
        try:
            row = autopilot_web.media_from_creative_asset(session, draft, asset, _autopilot_manager_id())
        except campaign_media.MediaError as e:
            return jsonify({"error": str(e)}), 400
        upload_err = autopilot_web.try_upload_to_meta(session, row, company)
        existing = autopilot_web.media_for_draft(session, draft)
        idx = next((m["index"] for m in existing if m["id"] == row.id), None)
        try:
            autopilot_web.apply_and_persist_patch(
                session, draft, autopilot_web.media_patch_for_row(row, idx), source="USER_OVERRIDDEN",
                manager_id=_autopilot_manager_id(), actor="user", action="media_selected",
                details={"media_id": row.id, "creative_asset_id": asset.id, "upload_error": upload_err}, company=company, assets=assets,
            )
        except campaign_draft.DraftPatchError as e:
            return jsonify({"error": str(e)}), 400
        return jsonify({"ok": True, "media_id": row.id, "upload_error": upload_err, "draft": _autopilot_payload(session, draft, company, assets)})
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "media-from-kreativ")
    finally:
        session.close()


@app.route("/avtopilot/media/<int:media_id>")
@login_required
@module_required("target")
def autopilot_media_file(media_id: int):
    """Yuklangan faylni ko'rsatadi (faqat o'z kompaniyasi)."""
    from flask import send_file
    company = _current_company()
    session = get_session()
    try:
        row = session.get(db.CampaignDraftMedia, media_id)
        if row is None or company is None or row.company_id != company.id:
            abort(404)
        path = campaign_media.media_file_path(row)
        if not path.exists():
            abort(404)
        return send_file(str(path), mimetype=row.content_type or "application/octet-stream", max_age=3600)
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/preview")
@login_required
@module_required("target")
def autopilot_preview(draft_id: int):
    """?fmt=facebook_feed|facebook_mobile|instagram_feed|instagram_story|instagram_reels.
    Haqiqiy Meta preview (media Meta'da + sahifa bo'lsa) yoki {"local": true}."""
    company = _current_company()
    fmt = (request.args.get("fmt") or "instagram_feed").strip()
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        assets = autopilot_web.safe_meta_assets(company)
        media_url = None
        for m in autopilot_web.media_for_draft(session, draft, lambda mid: url_for("autopilot_media_file", media_id=mid)):
            if m["selected"] and m["kind"] == "image":
                media_url = m["url"]
                break
        return jsonify(autopilot_web.preview_for_draft(draft, company, assets, fmt, media_url=media_url))
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "preview")
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/summary")
@login_required
@module_required("target")
def autopilot_summary(draft_id: int):
    """Yakuniy tasdiq modali uchun xulosa + nashr oldi tekshiruv xabarlari."""
    company = _current_company()
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        ctx = company_context_module.build_company_context(company, session)
        assets = autopilot_web.safe_meta_assets(company)
        summary = campaign_draft.summary_for_review(draft.get_state(), ctx)
        gate = autopilot_web.publish_gate(draft, company, assets)
        return jsonify({"summary": summary, "can_publish": gate["can_publish"], "reasons": gate["reasons"]})
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "summary")
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/publish", methods=["POST"])
@login_required
@module_required("target")
def autopilot_publish(draft_id: int):
    """Meta'ga nashr (hammasi PAUSED). Faqat admin, faqat uchala tasdiq +
    tekshiruvlar o'tgan bo'lsa (`validate_for_publish`)."""
    denied = _autopilot_admin_json()
    if denied:
        return denied
    company = _current_company()
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        assets = autopilot_web.safe_meta_assets(company)
        # "failed" qoralama qayta uriniladi -- uning tekshiruvi `publish_draft`
        # ichida (resume rejimi); qolganlari uchun aniq sabablar ro'yxati bilan 400.
        reasons = [] if draft.status == "failed" else meta_publish.validate_for_publish(draft, company, assets)
        if reasons:
            return jsonify({"error": "Nashr qilib bo'lmaydi: " + " ".join(reasons), "errors": reasons,
                            "draft": _autopilot_payload(session, draft, company, assets)}), 400
        try:
            result = meta_publish.publish_draft(session, draft, company, manager_id=_autopilot_manager_id())
        except meta_publish.PublishError as e:
            session.refresh(draft)
            return jsonify({"error": e.friendly, "step": e.step, "draft": _autopilot_payload(session, draft, company, assets)}), 400
        return jsonify({"ok": True, "result": result, "draft": _autopilot_payload(session, draft, company, assets)})
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "publish")
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/activate", methods=["POST"])
@login_required
@module_required("target")
def autopilot_activate(draft_id: int):
    """PAUSED -> ACTIVE. Faqat admin, JSON {"confirm": true} shart (pul sarfi boshlanadi)."""
    denied = _autopilot_admin_json()
    if denied:
        return denied
    company = _current_company()
    data = request.get_json(silent=True) or {}
    if data.get("confirm") is not True:
        return jsonify({"error": "Faollashtirish uchun tasdiq kerak (confirm: true) -- reklama xarajati boshlanadi."}), 400
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        assets = autopilot_web.safe_meta_assets(company)
        try:
            result = meta_publish.activate_draft(session, draft, company, manager_id=_autopilot_manager_id())
        except meta_publish.PublishError as e:
            return jsonify({"error": e.friendly, "step": e.step, "draft": _autopilot_payload(session, draft, company, assets)}), 400
        return jsonify({"ok": True, "result": result, "draft": _autopilot_payload(session, draft, company, assets)})
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "activate")
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/sync", methods=["POST"])
@login_required
@module_required("target")
def autopilot_sync(draft_id: int):
    """"Yangilash": Meta'dagi haqiqiy holatni o'qib sync_status'ni aniqlaydi."""
    denied = _autopilot_admin_json()
    if denied:
        return denied
    company = _current_company()
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        if not draft.meta_campaign_id:
            return jsonify({"error": "Bu qoralama hali Meta'ga chiqarilmagan -- sinxronlash uchun avval nashr qiling."}), 400
        status = meta_publish.sync_draft_from_meta(session, draft, company)
        assets = autopilot_web.safe_meta_assets(company)
        return jsonify({"ok": True, "sync_status": status, "draft": _autopilot_payload(session, draft, company, assets)})
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "sync")
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/push", methods=["POST"])
@login_required
@module_required("target")
def autopilot_push(draft_id: int):
    """Nashr qilingan/import qilingan qoralamaning lokal o'zgarishlarini
    Meta'ga yuboradi. O'zgargan yo'llar -- oxirgi sinxronizatsiyadan keyingi
    audit yozuvlaridan (yoki JSON {"paths": [...]})."""
    denied = _autopilot_admin_json()
    if denied:
        return denied
    company = _current_company()
    data = request.get_json(silent=True) or {}
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        if not draft.all_approved:
            return jsonify({"error": "Meta'ga yuborishdan oldin uchala darajani qayta tasdiqlang."}), 400
        paths = [p for p in (data.get("paths") or []) if campaign_draft.is_allowed_path(p)] or autopilot_web.changed_paths_since_sync(session, draft)
        if not paths:
            return jsonify({"error": "Meta'ga yuboriladigan o'zgarish yo'q."}), 400
        try:
            result = meta_publish.push_updates_to_meta(session, draft, company, paths, manager_id=_autopilot_manager_id())
        except meta_publish.PublishError as e:
            return jsonify({"error": e.friendly, "step": e.step}), 400
        assets = autopilot_web.safe_meta_assets(company)
        return jsonify({"ok": True, "result": result, "draft": _autopilot_payload(session, draft, company, assets)})
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == 404:
            raise
        return _autopilot_json_error(e, "push")
    finally:
        session.close()


@app.route("/avtopilot/<int:draft_id>/archive", methods=["POST"])
@login_required
@module_required("target")
def autopilot_archive(draft_id: int):
    """Qoralamani arxivlaydi (Meta'dagi obyektlarga tegmaydi)."""
    denied = _autopilot_admin_json()
    if denied:
        if request.is_json:
            return denied
        flash("Bu amal faqat admin uchun.", "error")
        return redirect(url_for("autopilot_list"))
    company = _current_company()
    session = get_session()
    try:
        draft = _autopilot_load_draft(session, draft_id, company)
        draft.status = "archived"
        draft.updated_at = dt.datetime.utcnow()
        autopilot_web.log_event(session, draft, actor="user", action="archived", scope="all", details={}, manager_id=_autopilot_manager_id())
        session.commit()
        if request.is_json:
            return jsonify({"ok": True})
        flash("Qoralama arxivlandi.", "success")
        return redirect(url_for("autopilot_list"))
    finally:
        session.close()


@app.route("/avtopilot/api/search-geo")
@login_required
@module_required("target")
def autopilot_search_geo():
    """Qo'lda hudud tanlash (typeahead): ?q=Toshkent -> Meta geo nomzodlari."""
    company = _current_company()
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"results": []})
    token = company.get_meta_access_token() if company is not None else None
    if not token:
        return jsonify({"results": [], "error": "Meta ulanmagan -- hudud qidiruvi ishlamaydi."})
    try:
        hits = meta_api.search_geo_location(q, access_token=token)
    except Exception as e:  # noqa: BLE001
        return jsonify({"results": [], "error": meta_api.safe_error_message(e)})
    out = [{"key": h.get("key"), "name": h.get("name"), "type": h.get("type"), "country_code": h.get("country_code"), "region": h.get("region")} for h in hits[:15] if h.get("key")]
    out.sort(key=lambda h: 0 if (h.get("country_code") or "").upper() == "UZ" else 1)
    return jsonify({"results": out})


@app.route("/avtopilot/api/search-interests")
@login_required
@module_required("target")
def autopilot_search_interests():
    """Qo'lda qiziqish tanlash (typeahead): ?q=Furniture -> Meta interest ID'lari."""
    company = _current_company()
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"results": []})
    token = company.get_meta_access_token() if company is not None else None
    if not token:
        return jsonify({"results": [], "error": "Meta ulanmagan -- qiziqish qidiruvi ishlamaydi."})
    try:
        hits = meta_api.search_targeting_interests(q, access_token=token, limit=10)
    except Exception as e:  # noqa: BLE001
        return jsonify({"results": [], "error": meta_api.safe_error_message(e)})
    return jsonify({"results": hits})


# ---------------------------------------------------------------------------
# Kreativ studiya (2026-09, foydalanuvchi so'rovi: "Autopilot'da rasmni
# foydalanuvchi qo'lda yuklaydi -- endi AI (OpenAI) orqali to'liq reklama
# rasmi yaratilsin: avval kompaniya haqida savol-javob (ma'lumot yetmasa),
# keyin generatsiya; 20 ta tayyor shablon; brauzerda tahrirlash (matn/logo
# pozitsiyasi); PNG/PDF yuklab olish; tayyor rasmni Avtopilot media
# bosqichida tanlash").
#
# Oqim: /kreativ (galereya) -> /kreativ/yangi (AI yoki shablon) ->
# /kreativ/<id> (holatga qarab: savol-javob / muharrir) -> POST brief /
# generate / layers -> eksport yoki Avtopilotga tanlash
# (POST /avtopilot/<draft_id>/media/from-kreativ, yuqorida).
#
# Qoidalar (Avtopilot bilan bir xil): server HAR javobda TO'LIQ yangilangan
# asset JSON'ini qaytaradi (`creative_web.serialize_asset`), JS uni bitta
# `store`ga yozib hammasini qayta chizadi; xatolar o'zbekcha JSON
# {"error": ...} (kvota tugasa `quota_exceeded: True`); boshqa kompaniya
# kreativi -- 404; ruxsat -- 'target' moduli (Avtopilot kabi), yozish
# amallari uchun qo'shimcha admin talab qilinmaydi (menejer ham rasm
# yaratadi). Brend kit (logo/ranglar) -- Sozlamalar > Brend, faqat admin
# o'zgartiradi. Katta yordamchilar `creative_web.py`/`creative_studio.py`da.
# ---------------------------------------------------------------------------

def _creative_load_asset(session, asset_id: int, company):
    """Kreativni yuklaydi -- tenant-filtr avtomatik (`_COMPANY_SCOPED_MODELS`),
    ustiga yana `company_id` tekshiruvi; topilmasa 404 (xuddi `_autopilot_load_draft`)."""
    asset = session.get(db.CreativeAsset, asset_id)
    if asset is None or company is None or asset.company_id != company.id:
        abort(404)
    return asset


def _creative_urls(asset, from_autopilot: "str | None") -> dict:
    urls = {
        "base": url_for("creative_editor", asset_id=asset.id),
        "image": url_for("creative_image_file", asset_id=asset.id),
        "base_image": url_for("creative_base_image_file", asset_id=asset.id),
        "export_png": url_for("creative_export_png", asset_id=asset.id),
        "export_pdf": url_for("creative_export_pdf", asset_id=asset.id),
        "list": url_for("creative_list"), "templates": url_for("creative_templates_gallery"), "new": url_for("creative_new"),
        "brand_settings": url_for("settings_brand_kit"), "brand_logo": url_for("brand_logo_file"), "pricing": url_for("pricing"),
        "target_create": url_for("creative_target_create", asset_id=asset.id) if meta_api.ads_management_enabled() else None, "autopilot_new": url_for("autopilot_new"),
        "carousel_create": url_for("creative_carousel_create"),
    }
    carousel = creative_carousel.info(asset)
    if carousel:
        urls["carousel_view"] = url_for("creative_carousel_view", group=carousel["group"])
    if from_autopilot and str(from_autopilot).isdigit():
        urls["from_autopilot_draft_id"] = int(from_autopilot)
        urls["autopilot"] = url_for("autopilot_review", draft_id=int(from_autopilot))
    return urls


def _creative_payload(session, asset, company) -> dict:
    ctx = company_context_module.build_company_context(company, session)
    return creative_web.serialize_asset(
        asset, creative_studio.get_brand_kit(session, company.id), creative_web.quota_info(session, company),
        ctx=ctx, urls=_creative_urls(asset, request.args.get("from_autopilot")),
        target=creative_web.target_options(ctx, can_create=(getattr(current_user, "role", None) == "admin")),
    )


def _creative_error(e: Exception, session=None, asset=None, company=None):
    """`CreativeError` -> 400 JSON (o'zbekcha) + TO'LIQ yangilangan asset
    (holat 'failed'ga o'tgan bo'lishi mumkin -- JS buni ko'rsatadi)."""
    payload, code = creative_web.error_payload(e)
    if session is not None and asset is not None and company is not None:
        try:
            payload["asset"] = _creative_payload(session, asset, company)
        except Exception:  # noqa: BLE001 -- xato javobini yana bir xato buzmasin
            logger.exception("Kreativ studiya: xato javobida asset serializatsiyasi yiqildi")
    return jsonify(payload), code


@app.route("/kreativ")
@login_required
@module_required("target")
def creative_list():
    company = _current_company()
    session = get_session()
    try:
        assets = creative_web.list_assets_for_company(session, company.id, lambda aid: url_for("creative_image_file", asset_id=aid)) if company else []
        quota = creative_web.quota_info(session, company) if company else {}
        from_autopilot = request.args.get("from_autopilot")
        draft_id = int(from_autopilot) if from_autopilot and from_autopilot.isdigit() else None
        brand_kit = creative_studio.get_brand_kit(session, company.id) if company else None
        preferred_styles = brand_kit.get_preferred_styles() if brand_kit is not None else None
        # 2026-09, foydalanuvchi so'rovi: shablonlar alohida sahifaga
        # yashirilmasin -- asosiy sahifada ham ko'rinsin (bir bosishda tanlash);
        # kompaniya uslub tanlovi bo'lsa -- shu uslubga mos shablonlar oldinga.
        templates = creative_web.template_cards(lambda key: url_for("static", filename=f"creative_templates/{key}.png"), preferred_styles=preferred_styles)
        # 2026-09, "birinchi marta kirganda uslub tanlash": kompaniya hali
        # tanlamagan/o'tkazib yubormagan bo'lsa (`style_onboarded_at` bo'sh)
        # oyna avtomatik ochiladi; `?open_style=1` -- Sozlamalar (Brend kit)
        # sahifasidagi "Uslubni sozlash" havolasi orqali istalgan payt qayta.
        style_onboarding = creative_web.style_onboarding_payload(brand_kit, urls={
            "styles": url_for("creative_style_preference"),
            "reference": url_for("creative_style_reference_upload"),
            "skip": url_for("creative_style_skip"),
            "settings": url_for("settings_brand_kit"),
        }) if company else None
        if style_onboarding is not None:
            style_onboarding["force_show"] = bool(request.args.get("open_style"))
        carousel_styles = creative_web.carousel_style_cards(_carousel_preview_url)
        return render_template("creative_list.html", assets=assets, quota=quota, from_autopilot=draft_id,
                               carousel_styles=carousel_styles,
                               aspect=request.args.get("aspect") or "", templates=templates,
                               templates_initial=creative_web.INLINE_TEMPLATES_INITIAL,
                               style_onboarding=style_onboarding)
    finally:
        session.close()


def _carousel_preview_url(style_key: str) -> str:
    return url_for("static", filename=f"creative_templates/carousel_{style_key}.png")


@app.route("/kreativ/karusel/yangi", methods=["POST"])
@login_required
@module_required("target")
def creative_carousel_create():
    """Karusel yaratish (OpenAI'siz, kvota sarflanmaydi). Forma: style,
    cards (3-6), aspect; ixtiyoriy source_asset_id -- tayyor kreativ foni bilan."""
    company = _current_company()
    if company is None:
        abort(404)
    session = get_session()
    try:
        source = None
        source_id = (request.form.get("source_asset_id") or "").strip()
        if source_id.isdigit():
            source = _creative_load_asset(session, int(source_id), company)
        try:
            cards_n = int(request.form.get("cards") or creative_carousel.DEFAULT_CARDS)
        except ValueError:
            cards_n = creative_carousel.DEFAULT_CARDS
        try:
            cards = creative_carousel.create_carousel(
                session, company, _autopilot_manager_id(), style_key=request.form.get("style") or "",
                n_cards=cards_n, source_asset=source, aspect=(request.form.get("aspect") or "1:1").strip(),
            )
        except creative_studio.CreativeError as e:
            flash(str(e), "error")
            return redirect(url_for("creative_editor", asset_id=source.id) if source else url_for("creative_list") + "#cs-carousel")
        flash(lang_module.translate("carousel.created", g.lang, n=len(cards)), "success")
        return redirect(url_for("creative_carousel_view", group=creative_carousel.info(cards[0])["group"]))
    finally:
        session.close()


@app.route("/kreativ/karusel/<group>")
@login_required
@module_required("target")
def creative_carousel_view(group: str):
    company = _current_company()
    session = get_session()
    try:
        rows = creative_carousel.group_assets(session, company.id, group) if company else []
        if not rows:
            abort(404)
        cards = []
        for a in rows:
            ready = a.status == "ready" and bool(a.final_storage_path)
            cards.append({"id": a.id, "title": a.title, "aspect": a.aspect,
                          "thumbnail_url": (url_for("creative_image_file", asset_id=a.id) + "?v=" + creative_web._version(a)) if ready else None})
        style = creative_carousel.get_style((creative_carousel.info(rows[0]) or {}).get("style"))
        return render_template("creative_carousel.html", cards=cards, group=group, style_name=style["name"])
    finally:
        session.close()


@app.route("/kreativ/karusel/<group>.zip")
@login_required
@module_required("target")
def creative_carousel_zip(group: str):
    company = _current_company()
    session = get_session()
    try:
        rows = creative_carousel.group_assets(session, company.id, group) if company else []
        if not rows:
            abort(404)
        try:
            data = creative_carousel.zip_bytes(rows)
        except creative_studio.CreativeError as e:
            flash(str(e), "error")
            return redirect(url_for("creative_carousel_view", group=group))
        return Response(data, mimetype="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="replix_karusel_{group}.zip"'})
    finally:
        session.close()


@app.route("/kreativ/shablonlar")
@login_required
@module_required("target")
def creative_templates_gallery():
    company = _current_company()
    session = get_session()
    try:
        brand_kit = creative_studio.get_brand_kit(session, company.id) if company else None
        preferred_styles = brand_kit.get_preferred_styles() if brand_kit is not None else None
        cards = creative_web.template_cards(lambda key: url_for("static", filename=f"creative_templates/{key}.png"), preferred_styles=preferred_styles)
        return render_template("creative_templates_gallery.html", templates=cards, categories=creative_templates.TEMPLATE_CATEGORIES,
                               carousel_styles=creative_web.carousel_style_cards(_carousel_preview_url),
                               from_autopilot=request.args.get("from_autopilot") or "")
    finally:
        session.close()


@app.route("/kreativ/uslub", methods=["POST"])
@login_required
@module_required("target")
def creative_style_preference():
    """Birinchi marta uslub tanlash (yoki Sozlamalar'dan qayta): JSON
    {"styles": ["minimalism", "luxury", ...]} -- ko'pi bilan 3 tasi,
    noma'lum tag'lar e'tiborsiz qoldiriladi (`save_style_preference`)."""
    company = _current_company()
    if company is None:
        return jsonify({"error": lang_module.translate("common.company_not_found", g.lang)}), 400
    body = request.get_json(silent=True) or {}
    styles = body.get("styles") if isinstance(body.get("styles"), list) else []
    session = get_session()
    try:
        kit = creative_studio.save_style_preference(session, company.id, [str(s) for s in styles])
        return jsonify({"ok": True, "brand": creative_web.brand_info(kit, url_for("brand_logo_file"), style_reference_url=url_for("brand_style_reference_file"))})
    finally:
        session.close()


@app.route("/kreativ/uslub/rasm", methods=["POST"])
@login_required
@module_required("target")
def creative_style_reference_upload():
    """Uslub namunasi (reference) rasmi -- keyingi generatsiyalar shu
    rasmning rang palitrasi/yorug'lik/kayfiyatiga yaqinlashtiriladi
    (ANIQ nusxa EMAS, `creative_studio.save_style_reference_image`)."""
    company = _current_company()
    if company is None:
        return jsonify({"error": lang_module.translate("common.company_not_found", g.lang)}), 400
    f = request.files.get("reference")
    if f is None or not f.filename:
        return jsonify({"error": "Rasm tanlanmadi."}), 400
    session = get_session()
    try:
        try:
            kit = creative_studio.save_style_reference_image(session, company.id, f, f.filename, f.content_type)
        except creative_studio.CreativeError as e:
            return jsonify({"error": str(e)}), 400
        return jsonify({"ok": True, "brand": creative_web.brand_info(kit, url_for("brand_logo_file"), style_reference_url=url_for("brand_style_reference_file"))})
    finally:
        session.close()


@app.route("/kreativ/uslub/otkazib-yuborish", methods=["POST"])
@login_required
@module_required("target")
def creative_style_skip():
    """Foydalanuvchi uslub tanlashni ATAYLAB o'tkazib yubordi -- majburiy
    emas, faqat oyna qayta avtomatik chiqmasligi uchun belgi qo'yiladi."""
    company = _current_company()
    if company is None:
        return jsonify({"error": lang_module.translate("common.company_not_found", g.lang)}), 400
    session = get_session()
    try:
        creative_studio.skip_style_onboarding(session, company.id)
        return jsonify({"ok": True})
    finally:
        session.close()


@app.route("/kreativ/yangi", methods=["GET", "POST"])
@login_required
@module_required("target")
def creative_new():
    """Boshlash: "AI bilan yaratish" (brifdan boshlab, `create_draft_asset`)
    YOKI "Shablondan boshlash" (`create_from_template`, OpenAI'siz --
    ixtiyoriy mahsulot fotosi bilan). POST -> yangi asset -> /kreativ/<id>."""
    company = _current_company()
    if company is None:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("dashboard"))
    template_key = (request.values.get("template_key") or "").strip()
    template = creative_templates.get_template(template_key) if template_key else None
    from_autopilot = (request.values.get("from_autopilot") or "").strip()
    session = get_session()
    try:
        quota = creative_web.quota_info(session, company)
        if request.method == "POST":
            mode = (request.form.get("mode") or "ai").strip()
            aspect = (request.form.get("aspect") or "").strip()
            try:
                if template_key and template is None:
                    raise creative_studio.CreativeError("Bunday shablon topilmadi.")
                if mode == "template":
                    if template is None:
                        raise creative_studio.CreativeError("Shablon tanlanmagan.")
                    f = request.files.get("product_image")
                    product_bytes = f.read() if (f is not None and f.filename) else None
                    asset = creative_studio.create_from_template(session, company, _autopilot_manager_id(), template["key"],
                                                                 product_image_bytes=product_bytes, aspect=aspect or None)
                    flash("Shablondan rasm tayyor -- matn va logotip joylashuvini muharrirda o'zgartiring.", "success")
                else:
                    asset = creative_studio.create_draft_asset(session, company, _autopilot_manager_id(),
                                                               template_key=template["key"] if template else None, aspect=aspect or "1:1")
                    # 2026-09, foydalanuvchi fikri ("savollar bir xil shablon
                    # bo'lmasin, agent ishlasin"): darhol AI-brif suhbatining
                    # BIRINCHI savolini olamiz (LLM ishlamasa ham ichkarida
                    # zaxira savolga tushadi -- hech qachon bloklamaydi).
                    ctx0 = company_context_module.build_company_context(company, session)
                    creative_studio.start_brief(session, asset, ctx0)
            except creative_studio.CreativeError as e:
                flash(str(e), "error")
                return render_template("creative_new.html", template=template, quota=quota, from_autopilot=from_autopilot,
                                       aspects=creative_web.ASPECT_LABELS), 400
            target = url_for("creative_editor", asset_id=asset.id)
            if from_autopilot.isdigit():
                target += f"?from_autopilot={from_autopilot}"
            return redirect(target)
        return render_template("creative_new.html", template=template, quota=quota, from_autopilot=from_autopilot,
                               aspects=creative_web.ASPECT_LABELS)
    finally:
        session.close()


@app.route("/kreativ/<int:asset_id>")
@login_required
@module_required("target")
def creative_editor(asset_id: int):
    company = _current_company()
    session = get_session()
    try:
        asset = _creative_load_asset(session, asset_id, company)
        # 2026-09, self-heal: eski (deploy'dan oldingi) yoki qandaydir
        # sabab bilan suhbatsiz qolgan 'collecting_brief' asset -- birinchi
        # ochilishda AI-brif suhbatining birinchi savoli olinadi (idempotent
        # -- suhbat allaqachon bo'lsa hech narsa qilmaydi/LLM chaqirmaydi).
        if asset.status == "collecting_brief" and not asset.get_brief_conversation():
            ctx0 = company_context_module.build_company_context(company, session)
            creative_studio.start_brief(session, asset, ctx0)
        payload = _creative_payload(session, asset, company)
        return render_template("creative_editor.html", asset_json=payload, asset=payload)
    finally:
        session.close()


@app.route("/kreativ/<int:asset_id>/brief", methods=["POST"])
@login_required
@module_required("target")
def creative_brief_answer(asset_id: int):
    """AI-brif suhbatiga erkin matndagi javob: JSON {"message": "..."}
    (2026-09, YANGI -- AI agent keyingi savolni foydalanuvchi aytganiga
    qarab o'zi tanlaydi, `creative_studio.answer_brief`). ESKI shakl --
    {"key": ..., "value": ...} -- ORQAGA MOSLIK uchun hali ham qo'llab-
    quvvatlanadi (`submit_brief_answer`, masalan deploy'dan oldin
    boshlangan yoki JS eski keshi bilan ochilgan sahifalar uchun)."""
    company = _current_company()
    body = request.get_json(silent=True) or {}
    session = get_session()
    try:
        asset = _creative_load_asset(session, asset_id, company)
        try:
            if "message" in body:
                ctx = company_context_module.build_company_context(company, session)
                creative_studio.answer_brief(session, asset, str(body.get("message") or ""), ctx=ctx)
            else:
                creative_studio.submit_brief_answer(session, asset, str(body.get("key") or ""), str(body.get("value") or ""))
        except creative_studio.CreativeError as e:
            return _creative_error(e, session, asset, company)
        return jsonify({"ok": True, "asset": _creative_payload(session, asset, company)})
    finally:
        session.close()


@app.route("/kreativ/<int:asset_id>/ozgartir", methods=["POST"])
@login_required
@module_required("target")
def creative_chat_edit(asset_id: int):
    """"AI bilan tezkor o'zgartirish" chat qutisi (2026-09, foydalanuvchi
    so'rovi -- allaqachon tayyor rasmni "logotipni kattaroq qil" kabi
    buyruq bilan tuzatish): `chat_edit_layers` -- OpenAI rasm-generatsiyasi
    QAYTA chaqirilmaydi, faqat mavjud qatlamlar ustidan kichik patch +
    Pillow qayta chizish (kvota sarflanmaydi). JSON {"message": "..."}."""
    company = _current_company()
    body = request.get_json(silent=True) or {}
    session = get_session()
    try:
        asset = _creative_load_asset(session, asset_id, company)
        try:
            ctx = company_context_module.build_company_context(company, session)
            _, reply = creative_studio.chat_edit_layers(session, asset, ctx, str(body.get("message") or ""))
        except creative_studio.CreativeError as e:
            return _creative_error(e, session, asset, company)
        return jsonify({"ok": True, "reply": reply, "asset": _creative_payload(session, asset, company)})
    finally:
        session.close()


def _creative_run_generation(asset_id: int, fn):
    company = _current_company()
    session = get_session()
    try:
        asset = _creative_load_asset(session, asset_id, company)
        try:
            fn(session, asset, company, plans.get_plan(company.plan))
        except creative_studio.CreativeError as e:
            return _creative_error(e, session, asset, company)
        except Exception as e:  # noqa: BLE001 -- friendly 500 (xom matn/token yo'q)
            logger.exception("Kreativ studiya: generatsiya kutilmagan xato (asset=%s)", asset_id)
            return _creative_error(e, session, asset, company)
        return jsonify({"ok": True, "asset": _creative_payload(session, asset, company)})
    finally:
        session.close()


@app.route("/kreativ/<int:asset_id>/generate", methods=["POST"])
@login_required
@module_required("target")
def creative_generate(asset_id: int):
    """`generate_base_image` -- SINXRON (bir chaqiruvda tugaydi, JS kutadi).
    Brif to'liq bo'lmasa / kvota tugagan bo'lsa friendly 400."""
    return _creative_run_generation(asset_id, creative_studio.generate_base_image)


@app.route("/kreativ/<int:asset_id>/regenerate", methods=["POST"])
@login_required
@module_required("target")
def creative_regenerate(asset_id: int):
    """Yangi fon (kvota YANA sarflanadi), tahrirlangan qatlamlar saqlanadi."""
    return _creative_run_generation(asset_id, creative_studio.regenerate_base_image)


@app.route("/kreativ/<int:asset_id>/layers", methods=["POST"])
@login_required
@module_required("target")
def creative_save_layers(asset_id: int):
    """JSON {"layers": [...]} -> tekshirib saqlaydi va server QAYTA chizadi
    (OpenAI chaqirilmaydi, kvota sarflanmaydi)."""
    company = _current_company()
    session = get_session()
    try:
        asset = _creative_load_asset(session, asset_id, company)
        try:
            layers = creative_web.parse_layers_body(request.get_json(silent=True))
            creative_studio.set_layers(session, asset, layers)
        except creative_studio.CreativeError as e:
            return _creative_error(e, session, asset, company)
        return jsonify({"ok": True, "asset": _creative_payload(session, asset, company)})
    finally:
        session.close()


def _creative_send_png(asset_id: int, *, base: bool = False, download: bool = False):
    from flask import send_file
    company = _current_company()
    session = get_session()
    try:
        asset = _creative_load_asset(session, asset_id, company)
        if base:
            path = creative_studio.asset_base_image_path(asset)
            if path is None or not path.exists():
                abort(404)
        else:
            try:
                path = creative_studio.export_png_path(asset)
            except creative_studio.CreativeError:
                abort(404)
        name = f"replix_kreativ_{asset.id}.png"
        # Rasm saqlashda o'zgaradi -- URL'da `?v=` kesh-buster bor, shuning
        # uchun qisqa muddatli kesh xavfsiz (`conditional` ETag/Last-Modified bilan).
        return send_file(str(path), mimetype="image/png", as_attachment=download, download_name=name if download else None,
                         max_age=300, conditional=True)
    finally:
        session.close()


@app.route("/kreativ/<int:asset_id>/rasm.png")
@login_required
@module_required("target")
def creative_image_file(asset_id: int):
    """Yakuniy rasm (<img src> uchun)."""
    return _creative_send_png(asset_id)


@app.route("/kreativ/<int:asset_id>/fon.png")
@login_required
@module_required("target")
def creative_base_image_file(asset_id: int):
    """Matnsiz fon (muharrir canvas'i qatlamlarni shu ustiga o'zi chizadi)."""
    return _creative_send_png(asset_id, base=True)


@app.route("/kreativ/<int:asset_id>/eksport.png")
@login_required
@module_required("target")
def creative_export_png(asset_id: int):
    return _creative_send_png(asset_id, download=True)


@app.route("/kreativ/<int:asset_id>/eksport.pdf")
@login_required
@module_required("target")
def creative_export_pdf(asset_id: int):
    from flask import send_file
    company = _current_company()
    session = get_session()
    try:
        asset = _creative_load_asset(session, asset_id, company)
        try:
            out = creative_studio.CREATIVE_ROOT / str(asset.company_id) / str(asset.id) / "export.pdf"
            creative_studio.export_pdf(asset, out)
        except creative_studio.CreativeError as e:
            flash(str(e), "error")
            return redirect(url_for("creative_editor", asset_id=asset.id))
        return send_file(str(out), mimetype="application/pdf", as_attachment=True, download_name=f"replix_kreativ_{asset.id}.pdf", max_age=0)
    finally:
        session.close()


@app.route("/kreativ/<int:asset_id>/ochirish", methods=["POST"])
@login_required
@module_required("target")
def creative_delete(asset_id: int):
    company = _current_company()
    session = get_session()
    try:
        asset = _creative_load_asset(session, asset_id, company)
        creative_studio.delete_asset(session, asset)
        if request.is_json:
            return jsonify({"ok": True})
        flash("Kreativ o'chirildi.", "success")
        return redirect(url_for("creative_list"))
    finally:
        session.close()


@app.route("/kreativ/<int:asset_id>/target-yarat", methods=["POST"])
@login_required
@module_required("target")
def creative_target_create(asset_id: int):
    """2026-09, "Targetga ochish": TAYYOR kreativdan bir bosishda Avtopilot
    qoralamasi. Tana (forma yoki JSON): objective, budget, location,
    duration_days, product_focus (ixtiyoriy -- bo'lmasa kreativ brifi/
    sarlavhasi). AI rejalashtiruvchi maqsad+byudjetni profildan taxmin qila
    OLMAYDI (`ai_campaign_planner.missing_questions` -- mavjud "kamchilik"
    mexanizmi): yetishmasa qoralama YARATILMAYDI, foydalanuvchi mavjud
    wizard'ga (`/avtopilot/yangi?creative_asset_id=...`) yo'naltiriladi --
    u yerda kreativ allaqachon biriktirilgan, maydonlar oldindan
    to'ldirilgan. Hammasi bo'lsa: reja -> qoralama -> kreativ media qilib
    biriktiriladi -> /avtopilot/<id>. Ruxsat: faqat admin (qoralama
    yaratish kabi). Hech qachon xom xato/yiqilish -- doim tushunarli sahifa."""
    company = _current_company()
    wants_json = request.is_json
    body = (request.get_json(silent=True) or {}) if wants_json else request.form
    session = get_session()
    try:
        asset = _creative_load_asset(session, asset_id, company)
        editor_url = url_for("creative_editor", asset_id=asset.id)

        def _fail(msg: str, code: int = 400):
            if wants_json:
                return jsonify({"error": msg}), code
            flash(msg, "error")
            return redirect(editor_url)

        if current_user.role != "admin":
            return _fail("Kampaniya tuzish faqat admin uchun. Menejer sifatida rasmni faqat yaratishingiz/eksport qilishingiz mumkin.", 403)
        if asset.status != "ready" or not asset.final_storage_path:
            return _fail("Avval rasmni yaratib, saqlang -- keyin targetga ochish mumkin.")

        ctx = company_context_module.build_company_context(company, session)
        assets = autopilot_web.safe_meta_assets(company)
        conn = autopilot_web.connection_status(company, assets)
        brief = asset.get_brief_answers()
        product_focus = (str(body.get("product_focus") or "").strip() or (brief.get("focus") or "").strip() or (asset.title or "").strip() or None)
        objective = str(body.get("objective") or "").strip().upper()
        answers = {
            "objective": objective, "budget": str(body.get("budget") or "").strip(),
            "duration_days": str(body.get("duration_days") or "").strip() or ai_campaign_planner.DEFAULT_DURATION_DAYS,
            "product_focus": product_focus, "currency": conn.get("currency"),
            "media": f"rasm (Kreativ studiya #{asset.id})",
        }
        location_name = str(body.get("location") or "").strip()
        if location_name:
            answers["locations"] = [location_name]
        missing = ai_campaign_planner.missing_questions(ctx, answers)
        if missing:
            params = {"creative_asset_id": asset.id}
            if product_focus:
                params["product_focus"] = product_focus[:300]
            if objective in campaign_draft.OBJECTIVE_META:
                params["objective"] = objective
            if answers["budget"]:
                params["budget"] = answers["budget"]
            wizard_url = url_for("autopilot_new", **params)
            msg = "Kampaniya uchun yana bir nechta ma'lumot kerak: " + "; ".join(q["question"] for q in missing) + ". Rasm allaqachon biriktirilgan."
            if wants_json:
                return jsonify({"ok": False, "needs_input": True, "missing": missing, "redirect": wizard_url, "error": msg}), 200
            flash(msg, "warning")
            return redirect(wizard_url)

        try:
            draft = _autopilot_create_ai_draft(session, company, ctx, assets, answers, autopilot_web.resolve_geo_factory(company))
        except ai_campaign_planner.PlannerUnavailableError as e:
            return _fail(str(e), 503)
        except campaign_draft.DraftPatchError as e:
            return _fail(str(e), 400)
        except Exception:  # noqa: BLE001 -- friendly xato, xom matn faqat logda
            logger.exception("Kreativ studiya: targetga ochishda reja tuzilmadi (asset=%s)", asset_id)
            return _fail("AI reja tuzilmadi -- birozdan keyin qayta urinib ko'ring yoki Avtopilotda qo'lda boshlang.", 500)
        attach_err = _autopilot_attach_creative(session, draft, asset, company, assets)
        review_url = url_for("autopilot_review", draft_id=draft.id)
        if wants_json:
            return jsonify({"ok": True, "draft_id": draft.id, "redirect": review_url, "attach_error": attach_err})
        if attach_err:
            flash(attach_err, "error")
        flash("AI reja tuzdi va kreativ reklama rasmi sifatida biriktirildi -- endi har bir darajani ko'rib chiqing va tasdiqlang.", "success")
        return redirect(review_url)
    finally:
        session.close()


@app.route("/sozlamalar/brend", methods=["GET", "POST"])
@login_required
@module_required("target")
def settings_brand_kit():
    """Brend kit: logotip (PNG/JPG/WEBP, 8 MB) + ikkita rang. Ko'rish --
    'target' modulidagi har kim (muharrirdan havola bor), o'zgartirish --
    faqat admin (xuddi kompaniya ma'lumotlari kabi)."""
    company = _current_company()
    if company is None:
        flash(lang_module.translate("common.company_not_found", g.lang), "error")
        return redirect(url_for("dashboard"))
    session = get_session()
    try:
        if request.method == "POST":
            if current_user.role != "admin":
                flash(lang_module.translate("brand_kit.admin_only", g.lang), "error")
                return redirect(url_for("settings_brand_kit"))
            try:
                f = request.files.get("logo")
                if f is not None and f.filename:
                    creative_studio.save_brand_logo(session, company.id, f, f.filename, f.content_type)
                creative_studio.save_brand_colors(session, company.id, request.form.get("primary_color"), request.form.get("secondary_color"))
                flash(lang_module.translate("brand_kit.saved_flash", g.lang), "success")
            except creative_studio.CreativeError as e:
                flash(str(e), "error")
            return redirect(url_for("settings_brand_kit"))
        kit = creative_studio.get_brand_kit(session, company.id)
        brand = creative_web.brand_info(kit, url_for("brand_logo_file"), style_reference_url=url_for("brand_style_reference_file"))
        if brand["logo_url"] and kit is not None and kit.updated_at:
            brand["logo_url"] += f"?v={int(kit.updated_at.timestamp())}"
        if brand["style_reference_url"] and kit is not None and kit.updated_at:
            brand["style_reference_url"] += f"?v={int(kit.updated_at.timestamp())}"
        nxt = (request.args.get("next") or "").strip()
        back_url = nxt if (nxt.startswith("/") and not nxt.startswith("//")) else url_for("settings_hub")
        return render_template("brand_kit_form.html", brand=brand, back_url=back_url)
    finally:
        session.close()


@app.route("/sozlamalar/brend/logo")
@login_required
@module_required("target")
def brand_logo_file():
    """Kompaniya logotipi (faqat o'ziniki) -- forma preview + canvas uchun."""
    from flask import send_file
    company = _current_company()
    session = get_session()
    try:
        kit = creative_studio.get_brand_kit(session, company.id) if company else None
        # Fon kesilgan nusxa (`logo_clean.png`) bo'lsa o'sha beriladi -- u
        # doim PNG; asl fayl bo'lsa o'z turi.
        path = creative_studio.brand_logo_file_path(kit)
        if not path or not path.exists():
            abort(404)
        mimetype = "image/png" if path.suffix.lower() == ".png" else (kit.logo_content_type or "image/png")
        return send_file(str(path), mimetype=mimetype, max_age=300, conditional=True)
    finally:
        session.close()


@app.route("/sozlamalar/brend/uslub-rasm")
@login_required
@module_required("target")
def brand_style_reference_file():
    """Kompaniyaning uslub namunasi (reference) rasmi -- Sozlamalar
    (Brend kit) sahifasidagi preview va onboarding oynasidagi holat uchun."""
    from flask import send_file
    company = _current_company()
    session = get_session()
    try:
        kit = creative_studio.get_brand_kit(session, company.id) if company else None
        path = creative_studio.brand_style_reference_path(kit)
        if not path or not path.exists():
            abort(404)
        mimetype = kit.style_reference_content_type or "image/jpeg"
        return send_file(str(path), mimetype=mimetype, max_age=300, conditional=True)
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Admin: anketa savollari (lead detail sahifasida ko'rinadigan qo'shimcha maydonlar)
# ---------------------------------------------------------------------------

@app.route("/settings/fields", methods=["GET", "POST"])
@login_required
@module_required("settings")
def custom_fields_settings():
    session = get_session()
    try:
        if request.method == "POST":
            action = request.form.get("action")
            if action == "add":
                label = request.form.get("label", "").strip()
                field_type = request.form.get("field_type", "text")
                options = request.form.get("options", "").strip()
                if label:
                    key = "".join(ch if ch.isalnum() else "_" for ch in label.lower()).strip("_")
                    if session.query(CustomField).filter_by(key=key).first():
                        key = f"{key}_{int(dt.datetime.utcnow().timestamp())}"
                    max_order = session.query(CustomField).count()
                    session.add(CustomField(key=key, label=label, field_type=field_type, options=options or None, sort_order=max_order, company_id=current_user.company_id))
                    session.commit()
                    flash("Savol qo'shildi.", "success")
            elif action == "toggle":
                field_id = request.form.get("field_id")
                cf = session.get(CustomField, int(field_id)) if field_id else None
                if cf:
                    cf.is_active = not cf.is_active
                    session.commit()
            elif action == "delete":
                field_id = request.form.get("field_id")
                cf = session.get(CustomField, int(field_id)) if field_id else None
                if cf:
                    session.delete(cf)
                    session.commit()
                    flash("Savol o'chirildi.", "success")
            return redirect(url_for("custom_fields_settings"))

        all_fields = session.query(CustomField).order_by(CustomField.sort_order).all()
        rows = [{"id": f.id, "label": f.label, "field_type": f.field_type, "options": f.options, "is_active": f.is_active} for f in all_fields]
    finally:
        session.close()
    return render_template("custom_fields.html", fields=rows)


# ---------------------------------------------------------------------------
# Admin: raqobatchilar ro'yxati (2026-08, foydalanuvchi so'rovi -- Meta Ad
# Library orqali har 2 kunda AYLANMA (rotation) tartibda BITTA raqobatchi
# avtomatik tahlil qilinadi va Telegram'ga yuboriladi -- ro'yxatni shu
# yerdan qo'shish/o'chirish/tahrirlash mumkin).
#
# 2026-09, foydalanuvchi so'rovi ("ad library qo'shsak bo'lar ekan ...
# ad library interfeysini ulab qo'yish kerak ... yulduzcha orqali
# bizneslani akkauntlani saqlash"): shu sahifaga JONLI Ad Library qidiruvi
# qo'shildi (`?q=...`) -- topilgan har bir sahifa/biznes natijasining
# yonidagi "☆ Kuzatuvga qo'sh" tugmasi bosilsa, o'sha `page_name` yangi
# `Competitor` sifatida saqlanadi (mavjud bo'lsa -- qayta qo'shilmaydi).
# ---------------------------------------------------------------------------

def _search_grouped_competitor_ads(query_term, session, limit=20):
    """Ad Library'dan qidirib, natijalarni sahifa (page_name) bo'yicha
    guruhlaydi -- bir nechta joydan (asosiy qidiruv sahifasi VA yozayotganda
    ishlaydigan jonli taklif paneli) qayta ishlatiladi, shu bilan ikkalasi
    ham bir xil mantiqda ishlashini kafolatlaydi.

    2026-09, foydalanuvchi so'rovi ("qo'shimcha nechta reklama hozir
    yoqilganini ko'rsatish kerak"): ILGARI faqat has_active (bor/yo'q)
    bulean saqlanardi -- endi har bir sahifa uchun HOZIR ishlab turgan
    reklamalar SONI (active_count) BARCHA topilgan reklamalar bo'yicha
    hisoblanadi (faqat ko'rsatiladigan 2 tasi emas).
    """
    try:
        raw_results = meta_api.search_ad_library(query_term, limit=limit)
    except meta_api.MetaAPIError as e:
        return None, meta_api.safe_error_message(e)
    except Exception as e:
        return None, meta_api.safe_error_message(e)

    tracked_names = {n.lower() for (n,) in session.query(Competitor.name).all()}
    grouped: dict[str, dict] = {}
    order: list[str] = []
    # Ad Library sahifasidan (adlib_scraper) kelgan natijada video/rasm bor --
    # ko'proq namuna ko'rsatamiz.
    has_media = any(ad.get("preview_image_url") for ad in raw_results)
    MAX_AD_EXAMPLES = 4 if has_media else 2
    now_utc = dt.datetime.utcnow()
    for ad in raw_results:
        page_name = (ad.get("page_name") or "").strip()
        if not page_name:
            continue
        key = page_name.lower()
        if key not in grouped:
            grouped[key] = {"page_name": page_name, "page_id": ad.get("page_id"), "ads": [], "active_count": 0,
                            "page_picture_url": ad.get("page_picture_url"), "page_like_count": ad.get("page_like_count")}
            order.append(key)
        bucket = grouped[key]
        # `ad_delivery_stop_time` bo'sh/yo'q bo'lsa -- reklama HALI ham
        # ishlab turibdi degani (2026-09, foydalanuvchi so'rovi: "poiskda
        # reklamasi bor yoki yo'qligi ko'rinsin, fayk akkauntlar ko'p").
        # BARCHA topilgan reklamalar bo'yicha hisoblanadi (faqat
        # ko'rsatiladigan 2 tasi emas), aks holda sahifada aslida faol
        # reklama bo'la turib "yo'q"/kam son ko'rinishi mumkin edi.
        if not ad.get("ad_delivery_stop_time"):
            bucket["active_count"] += 1
        if len(bucket["ads"]) >= MAX_AD_EXAMPLES:
            continue
        bodies = ad.get("ad_creative_bodies") or []
        started = None
        try:
            started = dt.datetime.strptime((ad.get("ad_delivery_start_time") or "")[:10], "%Y-%m-%d")
        except ValueError:
            pass
        bucket["ads"].append({
            "snippet": (bodies[0].strip().replace("\n", " ")[:200] if bodies else ""),
            "snapshot_url": ad.get("ad_snapshot_url"),
            "preview_image_url": ad.get("preview_image_url"),
            "video_url": ad.get("video_url"),
            "cta_text": ad.get("cta_text"),
            "started": started.strftime("%d.%m.%Y") if started else None,
            "running_days": max(0, (now_utc - started).days) if started else None,
        })

    # 2026-09, foydalanuvchi so'rovi ("brendlarni aniq logo, nechta
    # obunachisi hammasi ko'rinsin ... fayk akkauntlar juda ko'p, aniq
    # brendni topish uchun kerak"): har bir topilgan sahifa uchun HAQIQIY
    # logotip + Facebook obunachilar soni qo'shiladi -- shu ikkalasi (jonli
    # reklama soni bilan birga) fayk/taqlid sahifalarni asl brenddan
    # ajratishga yordam beradi. Bitta sahifaning profili olinmasa (masalan
    # cheklangan) QIDIRUVNING QOLGANINI to'xtatmasligi uchun har biri
    # alohida try/except bilan o'raladi.
    #
    # MUHIM CHEKLOV: bu yerda faqat Facebook (Page) obunachilar soni
    # ko'rsatiladi. Instagram obunachilar sonini Meta Graph API orqali
    # FAQAT o'zingiz boshqaradigan/ulagan IG akkauntlar uchun olish mumkin
    # -- boshqa birovning (raqobatchining) Instagram akkаunti ochiq API
    # orqali umuman ko'rinmaydi (Meta bu ma'lumotni hech qanday tashqi
    # ilovaga bermaydi). Shuning uchun IG obunachi soni bu yerda qasddan
    # ko'rsatilmaydi -- soxta/noto'g'ri raqam berishdan ko'ra umuman
    # ko'rsatmaslik afzal.
    for key in order:
        bucket = grouped[key]
        profile = {}
        if bucket.get("page_id") and not bucket.get("page_picture_url"):
            try:
                profile = meta_api.get_page_public_profile(bucket["page_id"])
            except Exception:
                profile = {}
        bucket["picture_url"] = profile.get("picture_url") or bucket.get("page_picture_url")
        fan_count = profile.get("fan_count")
        if not isinstance(fan_count, int) and str(bucket.get("page_like_count") or "").isdigit():
            fan_count = int(bucket["page_like_count"])
        bucket["fan_count_display"] = (
            f"{fan_count:,}".replace(",", " ") + " obunachi" if isinstance(fan_count, int) else None
        )

    search_results = [
        {
            "page_name": grouped[key]["page_name"],
            "ads": grouped[key]["ads"],
            "already_tracked": key in tracked_names,
            "active_count": grouped[key]["active_count"],
            "picture_url": grouped[key]["picture_url"],
            "fan_count_display": grouped[key]["fan_count_display"],
        }
        for key in order
    ]
    return search_results, None


def _adlib_status() -> str:
    """Qidiruv xatosida: Ad Library sahifasini o'qish nega ishlamadi."""
    import adlib_scraper
    if not adlib_scraper.is_enabled():
        return "Ad Library sahifasidan o'qish o'chiq (Render → Environment: ADLIB_SCRAPER=1 qo'shing)."
    st = adlib_scraper._install_state
    if st["status"] == "installing":
        return "Ad Library uchun brauzer o'rnatilmoqda -- 2-3 daqiqadan keyin qayta qidiring."
    if st["status"] == "failed":
        return f"Brauzerni o'rnatib bo'lmadi: {st['error']}"
    if adlib_scraper.last_error:
        return f"Ad Library sahifasini o'qib bo'lmadi: {adlib_scraper.last_error}"
    return ""


def _ad_library_url(username: str, name: "str | None" = None, media_type: str = "all") -> str:
    """Meta Ad Library'ning rasmiy sahifasi -- raqobatchining BARCHA faol
    reklamalari (O'zbekistondagi tijoriy reklamalar ham) ko'rinadi.
    `media_type="video"` -- faqat video reklamalar."""
    from urllib.parse import urlencode
    return "https://www.facebook.com/ads/library/?" + urlencode({
        "active_status": "active", "ad_type": "all", "country": "ALL",
        "q": name or username, "search_type": "keyword_unordered", "media_type": media_type,
    })


@app.route("/raqobatchilar/instagram", methods=["GET"])
@login_required
@module_required("settings")
def ig_benchmark_page():
    """Instagram raqobatchi statistikasi: username(lar) -> so'nggi 12-30 post
    bo'yicha o'rtacha like/komment/ko'rish, ER, post chastotasi + reklamalari."""
    raw = request.args.get("u", "")
    usernames = ig_benchmark.parse_usernames(raw)
    limit = ig_benchmark.clamp_limit(request.args.get("n", ig_benchmark.DEFAULT_POSTS))
    data = None
    if usernames:
        data = ig_benchmark.compare(_current_company(), usernames, limit, force=request.args.get("refresh") == "1")
        for r in data["results"]:
            r["ad_library_url"] = _ad_library_url(r["username"], r.get("name"))
    elif raw.strip():
        flash("Username noto'g'ri. Masalan: dunyabunya yoki instagram.com/dunyabunya", "error")
    return render_template(
        "ig_benchmark.html", data=data, raw=raw, limit=limit,
        min_posts=ig_benchmark.MIN_POSTS, max_posts=ig_benchmark.MAX_POSTS,
    )


# ---------------------------------------------------------------------------
# Competitor Ads / Ad Library moduli (2026-10): services/ad_library/ ga qarang.
# Sahifa bo'sh holda ochiladi, qidiruv va "AI Analyze" JSON API orqali (loading /
# empty / error holatlari front-end'da).
# ---------------------------------------------------------------------------

@app.route("/raqobatchilar/reklamalar", methods=["GET"])
@login_required
@module_required("settings")
def competitor_ads_page():
    from services import ad_library
    from services.ad_library import analyzer as adlib_analyzer
    try:
        chain = [p.label for p in ad_library.provider_chain()]
    except ad_library.AdLibraryError:
        chain = []
    return render_template(
        "competitor_ads.html", initial_q=(request.args.get("q") or "").strip()[:200],
        providers=chain, ai_limit=adlib_analyzer.daily_limit(),
        ai_used=adlib_analyzer.usage_today(current_user.company_id),
    )


@app.route("/api/ad-library/search", methods=["GET"])
@login_required
@module_required("settings")
def api_ad_library_search():
    from services import ad_library
    from services.ad_library import store as adlib_store
    raw = (request.args.get("q") or "").strip()
    if len(raw) < 2:
        return jsonify({"ok": False, "error_code": "bad_query",
                        "error": lang_module.translate("cads.err_short_query", g.lang)}), 400
    query = ad_library.parse_query(
        raw, country=request.args.get("country") or "UZ",
        active_only=request.args.get("active", "1") != "0",
        limit=request.args.get("limit", type=int) or 30,
    )
    fallback_url = adlib_scraper.library_url(query.term or query.page_vanity or raw, query.country,
                                             active_only=query.active_only, page_id=query.page_id)
    try:
        ads, provider = ad_library.search_ads(query)
    except ad_library.AdLibraryError as e:
        return jsonify({"ok": False, "error_code": e.code, "error": str(e), "provider": e.provider,
                        "ad_library_url": fallback_url}), 502
    adlib_store.remember(current_user.company_id, ads)
    return jsonify({
        "ok": True, "provider": provider, "ad_library_url": fallback_url,
        "query": {"kind": query.kind, "term": query.term, "page_id": query.page_id,
                  "page_vanity": query.page_vanity, "country": query.country},
        "ads": [a.to_dict() for a in ads],
    })


@app.route("/api/ad-library/analyze", methods=["POST"])
@login_required
@module_required("settings")
def api_ad_library_analyze():
    from services.ad_library import analyzer as adlib_analyzer
    from services.ad_library import store as adlib_store
    payload = request.get_json(silent=True) or {}
    ad = adlib_store.get(current_user.company_id, str(payload.get("ad_id") or ""))
    if ad is None:
        return jsonify({"ok": False, "error_code": "not_found",
                        "error": lang_module.translate("cads.err_ad_expired", g.lang)}), 404
    try:
        res = adlib_analyzer.analyze_ad(ad, company_id=current_user.company_id)
    except adlib_analyzer.AnalyzeLimitReached as e:
        return jsonify({"ok": False, "error_code": e.code, "error": str(e)}), 429
    except adlib_analyzer.AnalyzeError as e:
        return jsonify({"ok": False, "error_code": e.code, "error": str(e)}), 502
    return jsonify({"ok": True, **res, "used_today": adlib_analyzer.usage_today(current_user.company_id),
                    "limit": adlib_analyzer.daily_limit()})


@app.route("/settings/competitors", methods=["GET", "POST"])
@login_required
@module_required("settings")
def competitors_settings():
    session = get_session()
    try:
        if request.method == "POST":
            action = request.form.get("action")
            if action in ("add", "star_add"):
                name = request.form.get("name", "").strip()
                domain = request.form.get("domain", "").strip() or None
                search_term = request.form.get("search_term", "").strip() or None
                if not name:
                    flash("Kompaniya nomini kiriting.", "error")
                else:
                    existing = (
                        session.query(Competitor)
                        .filter(func.lower(Competitor.name) == name.lower())
                        .first()
                    )
                    if existing:
                        flash(f"\"{name}\" allaqachon kuzatuv ro'yxatida bor.", "error")
                    else:
                        # 2026-09, tariflar qayta ko'rib chiqilganda qo'shildi
                        # (foydalanuvchi so'rovi: "uchtagacha ham raqobatchini
                        # belgilash mumkin bo'lsin birinchi boshlang'ich
                        # tarifda... keyingisi o'n tagacha... keyingisida
                        # cheksiz"): `manager_limit` tekshiruvidagi bilan BIR
                        # XIL naqsh -- `session.query(Competitor).count()`
                        # allaqachon joriy kompaniyaga (tenant-filtr orqali)
                        # cheklangan, shuning uchun qo'shimcha `company_id`
                        # filtri shart emas.
                        company_row = _current_company()
                        limit = plans.competitor_limit_for_plan(company_row.plan if company_row else None)
                        current_count = session.query(Competitor).count()
                        if limit is not None and current_count >= limit:
                            plan_name = plans.get_plan(company_row.plan if company_row else None).name
                            flash(
                                f"\"{plan_name}\" tarifida {limit} tagacha raqobatchi kuzatish mumkin -- "
                                f"limitga yetdingiz. Ko'proq raqobatchi uchun tarifni yangilang.", "error",
                            )
                        else:
                            session.add(Competitor(name=name, domain=domain, search_term=search_term, company_id=current_user.company_id))
                            session.commit()
                            flash(f"{name} raqobatchilar ro'yxatiga qo'shildi.", "success")
            elif action == "toggle":
                comp_id = request.form.get("competitor_id", "")
                c = session.get(Competitor, int(comp_id)) if comp_id.isdigit() else None
                if c:
                    c.is_active = not c.is_active
                    session.commit()
            elif action == "delete":
                comp_id = request.form.get("competitor_id", "")
                c = session.get(Competitor, int(comp_id)) if comp_id.isdigit() else None
                if c:
                    session.query(CompetitorAd).filter_by(competitor_id=c.id).delete()
                    session.query(CompetitorAnalysis).filter_by(competitor_id=c.id).delete()
                    session.delete(c)
                    session.commit()
                    flash("Raqobatchi o'chirildi.", "success")
            return redirect(url_for("competitors_settings", q=request.form.get("q") or None))

        query_term = (request.args.get("q") or "").strip()
        search_results = None
        search_error = None
        if query_term:
            # 2026-09, foydalanuvchi so'rovi ("ad library'ga o'xshab
            # variantlar chiqib kelsin ... 2 variant yaxshi"): natijalar
            # ICHKARIGA kirilmasdan, to'g'ridan-to'g'ri qidiruv natijasi
            # qatorida bir nechta namuna reklama bilan guruhlanadi. Mantiq
            # `_search_grouped_competitor_ads()`ga chiqarilgan -- yozayotganda
            # ishlaydigan jonli taklif paneli (`competitors_live_search`) ham
            # xuddi shu funksiyadan foydalanadi.
            search_results, search_error = _search_grouped_competitor_ads(query_term, session)

        all_competitors = session.query(Competitor).order_by(Competitor.created_at.desc()).all()
        rows = []
        for c in all_competitors:
            ads_count = session.query(CompetitorAd).filter_by(competitor_id=c.id, is_active=True).count()
            rows.append({
                "id": c.id, "name": c.name, "domain": c.domain,
                "search_term": c.search_term, "is_active": c.is_active,
                "active_ads_count": ads_count,
                "ad_library_url": _ad_library_url(c.search_term or c.name),
                "ad_library_video_url": _ad_library_url(c.search_term or c.name, media_type="video"),
                "last_analyzed_at": c.last_analyzed_at.strftime("%d.%m.%Y %H:%M") if c.last_analyzed_at else None,
            })
    finally:
        session.close()
    company_row = _current_company()
    competitor_limit = plans.competitor_limit_for_plan(company_row.plan if company_row else None)
    return render_template(
        "competitors.html", competitors=rows, query_term=query_term,
        search_results=search_results, search_error=search_error,
        ad_library_url=_ad_library_url(query_term) if query_term else None,
        adlib_status=_adlib_status() if search_error else None,
        ad_library_video_url=_ad_library_url(query_term, media_type="video") if query_term else None,
        rotation_days=competitor_analytics.ROTATION_DAYS,
        competitor_limit=competitor_limit,
    )


@app.route("/settings/competitors/live-search")
@login_required
@module_required("settings")
def competitors_live_search():
    """2026-09, foydalanuvchi so'rovi ("qidirilish -- brand nomini yozishga
    qarab -- logo, obunachi soni ko'rinib tursin"): Meta Ad Library'ning
    o'zidagi kabi, foydalanuvchi qidiruv maydoniga YOZAYOTGANDA (sahifa
    to'liq qayta yuklanmasdan) brend takliflari darhol ko'rinishi uchun
    yengil JSON endpoint. Front-end (`competitors.html`) buni debounce
    qilib (~350ms) chaqiradi va natijalarni qidiruv maydoni ostidagi
    ochiladigan panelga chizadi.

    MUHIM: bu Meta'ning o'zining ICHKI (ochiq bo'lmagan) taklif API'si
    EMAS -- bunday API ochiq emas. Bu yerda bizning mavjud ochiq Ad
    Library qidiruvimiz (`_search_grouped_competitor_ads`) qayta
    ishlatiladi, shuning uchun natija reklama matni bo'yicha qidiruvga
    asoslangan (sahifa nomlari bo'yicha to'g'ridan-to'g'ri katalog emas).
    """
    query_term = (request.args.get("q") or "").strip()
    if len(query_term) < 2:
        return jsonify({"results": []})
    import adlib_scraper
    if adlib_scraper.is_enabled():
        # Har harf bosilganda brauzer ochilmasin (~10 s, ko'p xotira) --
        # to'liq natija "Qidirish" bosilganda chiqadi.
        return jsonify({"results": []})
    session = get_session()
    try:
        results, error = _search_grouped_competitor_ads(query_term, session, limit=15)
    finally:
        session.close()
    if error or not results:
        return jsonify({"results": []})
    # Panel yengil bo'lishi uchun faqat kerakli maydonlar, ko'pi bilan 6 ta
    # taklif (reklama namunalari bu yerda kerak emas -- ular to'liq qidiruv
    # natijasida, forma yuborilgandan keyin ko'rinadi).
    trimmed = [
        {
            "page_name": r["page_name"],
            "picture_url": r["picture_url"],
            "fan_count_display": r["fan_count_display"],
            "active_count": r["active_count"],
            "already_tracked": r["already_tracked"],
        }
        for r in results[:6]
    ]
    return jsonify({"results": trimmed})


@app.route("/settings/competitors/<int:competitor_id>")
@login_required
@module_required("settings")
def competitor_detail(competitor_id):
    session = get_session()
    try:
        competitor = session.get(Competitor, competitor_id)
        if competitor is None:
            abort(404)
        ads = (
            session.query(CompetitorAd)
            .filter_by(competitor_id=competitor.id, is_active=True)
            .order_by(CompetitorAd.last_seen_at.desc())
            .limit(20)
            .all()
        )
        history = (
            session.query(CompetitorAnalysis)
            .filter_by(competitor_id=competitor.id)
            .order_by(CompetitorAnalysis.created_at.desc())
            .limit(10)
            .all()
        )
        data = {
            "id": competitor.id, "name": competitor.name, "domain": competitor.domain,
            "search_term": competitor.search_term, "is_active": competitor.is_active,
            "last_analyzed_at": competitor.last_analyzed_at.strftime("%d.%m.%Y %H:%M") if competitor.last_analyzed_at else None,
        }
        ad_rows = [{
            "page_name": a.page_name, "body_text": a.body_text,
            "snapshot_url": a.snapshot_url,
            "ad_started_at": a.ad_started_at.strftime("%d.%m.%Y") if a.ad_started_at else None,
        } for a in ads]
        history_rows = [{
            "summary_text": h.summary_text, "ads_analyzed_count": h.ads_analyzed_count,
            "created_at": h.created_at.strftime("%d.%m.%Y %H:%M") if h.created_at else None,
        } for h in history]
    finally:
        session.close()
    return render_template(
        "competitor_detail.html", competitor=data, ads=ad_rows, history=history_rows,
        rotation_days=competitor_analytics.ROTATION_DAYS,
    )


@app.route("/settings/competitors/<int:competitor_id>/analyze-now", methods=["POST"])
@login_required
@module_required("settings")
def competitor_analyze_now(competitor_id):
    try:
        result = competitor_analytics.analyze_competitor_now(competitor_id)
    except Exception as e:
        flash(f"Tahlil qilishda xatolik: {meta_api.safe_error_message(e)}", "error")
        return redirect(url_for("competitor_detail", competitor_id=competitor_id))
    if not result:
        flash("Raqobatchi topilmadi yoki o'chirilgan.", "error")
    else:
        flash("Tahlil yangilandi.", "success")
    return redirect(url_for("competitor_detail", competitor_id=competitor_id))


# ---------------------------------------------------------------------------
# Admin: voronka (funnel) bosqichlari
# ---------------------------------------------------------------------------

FUNNEL_COLORS = ["blue", "good", "bad", "warn", "dim"]
FUNNEL_CATEGORIES = [("active", "Faol (hali hal bo'lmagan)"), ("qualified", "Sifatli"), ("unqualified", "Sifatsiz"), ("sold", "Sotildi")]


@app.route("/settings/funnel", methods=["GET", "POST"])
@login_required
@module_required("settings")
def funnel_settings():
    session = get_session()
    try:
        if request.method == "POST":
            action = request.form.get("action")
            if action == "add":
                label = request.form.get("label", "").strip()
                category = request.form.get("category", "active")
                color = request.form.get("color", "blue")
                if label and category in dict(FUNNEL_CATEGORIES):
                    key = "".join(ch if ch.isalnum() else "_" for ch in label.lower()).strip("_")
                    if session.query(FunnelStage).filter_by(key=key).first():
                        key = f"{key}_{int(dt.datetime.utcnow().timestamp())}"
                    max_order = session.query(FunnelStage).count()
                    session.add(FunnelStage(key=key, label=label, category=category, color=color, sort_order=max_order, company_id=current_user.company_id))
                    session.commit()
                    flash(lang_module.translate("funnel.stage_added", g.lang), "success")
            elif action == "toggle":
                stage_id = request.form.get("stage_id")
                fs = session.get(FunnelStage, int(stage_id)) if stage_id else None
                if fs:
                    fs.is_active = not fs.is_active
                    session.commit()
            elif action == "delete":
                stage_id = request.form.get("stage_id")
                fs = session.get(FunnelStage, int(stage_id)) if stage_id else None
                if fs:
                    in_use = session.query(Lead).filter_by(status=fs.key).count()
                    if in_use:
                        flash(lang_module.translate("funnel.delete_blocked", g.lang, n=in_use), "error")
                    else:
                        session.delete(fs)
                        session.commit()
                        flash(lang_module.translate("funnel.stage_deleted", g.lang), "success")
            return redirect(url_for("funnel_settings"))

        all_stages = session.query(FunnelStage).order_by(FunnelStage.sort_order).all()
        rows = [{"id": s.id, "key": s.key, "label": s.label, "category": s.category, "color": s.color, "is_active": s.is_active} for s in all_stages]
    finally:
        session.close()
    categories_tr = [(k, lang_module.translate(f"funnel.category_{k}", g.lang)) for k, _ in FUNNEL_CATEGORIES]
    return render_template("funnel_settings.html", stages=rows, categories=categories_tr, colors=FUNNEL_COLORS)


# ---------------------------------------------------------------------------
# Admin: Telegram orqali qo'yilgan doimiy vazifalar (avtomatik yoqish/
# o'chirish jadvali + qo'shimcha doimiy hisobot vaqtlari) -- CRM'dan ham
# ko'rib/bekor qilib bo'lishi uchun (faqat Telegram buyrug'iga qaram bo'lmasin).
# ---------------------------------------------------------------------------

@app.route("/settings/tasks", methods=["GET", "POST"])
@login_required
@module_required("settings")
def standing_tasks_settings():
    from db import StandingTask, StandingReport
    session = get_session()
    try:
        if request.method == "POST":
            action = request.form.get("action")
            kind = request.form.get("kind")
            item_id = request.form.get("item_id")
            model = StandingTask if kind == "task" else StandingReport
            obj = session.get(model, int(item_id)) if item_id else None
            if obj:
                if action == "toggle":
                    obj.is_active = not obj.is_active
                    session.commit()
                elif action == "delete":
                    session.delete(obj)
                    session.commit()
                    flash(lang_module.translate("standing_tasks.deleted_flash", g.lang), "success")
            return redirect(url_for("standing_tasks_settings"))

        tasks = session.query(StandingTask).order_by(StandingTask.created_at.desc()).all()
        reports = session.query(StandingReport).order_by(StandingReport.created_at.desc()).all()
        task_rows = [
            {"id": t.id, "chat_id": t.chat_id, "object_name": t.object_name or t.object_id,
             "on_time": t.on_time, "off_time": t.off_time, "is_active": t.is_active,
             "last_state": t.last_desired_state, "last_error": t.last_error}
            for t in tasks
        ]
        report_rows = [
            {"id": r.id, "chat_id": r.chat_id, "time_hhmm": r.time_hhmm,
             "label": r.label, "is_active": r.is_active, "last_sent_date": r.last_sent_date}
            for r in reports
        ]
    finally:
        session.close()
    return render_template("standing_tasks.html", tasks=task_rows, reports=report_rows)


# ---------------------------------------------------------------------------
# Health / manual trigger (fallback, CRON_SECRET bilan himoyalangan)
# ---------------------------------------------------------------------------

@app.route("/api/health", methods=["GET"])
def health():
    # 2026-09, xavfsizlik auditi (item 12): ilgari bu endpoint HECH qanday
    # autentifikatsiyasiz, qaysi maxfiy o'zgaruvchilar (Telegram/Anthropic/
    # OpenAI/Meta token, DB, CRON_SECRET) sozlanganini (qiymatisiz, faqat
    # true/false) HAR KIMGA ko'rsatardi -- bu keraksiz infratuzilma
    # ma'lumoti sizib chiqishi (masalan qaysi integratsiyalar aktiv ekanini
    # tashqi kuzatuvchiga oshkor qiladi). Render/monitoring uptime-tekshiruvi
    # buzilmasligi uchun `{"ok": true}` HAMON autentifikatsiyasiz qaytadi --
    # faqat BATAFSIL diagnostika endi `CRON_SECRET` bilan himoyalangan
    # (xuddi `/api/trigger/<job>` kabi).
    if not CRON_SECRET or request.args.get("secret") != CRON_SECRET:
        return jsonify({"ok": True})
    return jsonify({
        "ok": True,
        "telegram_token_set": bool(TELEGRAM_TOKEN),
        "anthropic_key_set": bool(os.environ.get("ANTHROPIC_API_KEY")),
        "openai_key_set": bool(os.environ.get("OPENAI_API_KEY")),
        "meta_token_set": bool(os.environ.get("META_ACCESS_TOKEN")),
        "meta_page_id_set": bool(os.environ.get("META_PAGE_ID")),
        "database_configured": bool(os.environ.get("DATABASE_URL")),
        "cron_secret_set": bool(CRON_SECRET),
        "moizvonki_configured": call_sync.is_configured(),
        "ffmpeg_available": call_analysis.ffmpeg_available(),
        "ffprobe_available": call_analysis.ffprobe_available(),
        # 2026-09, foydalanuvchi so'rovi ("sms xabarnoma ishlamayapti,
        # ulanmayapti... qayerda xato bo'layotganini aniq bilsam"): Payme
        # SUBSCRIBE (kartadan avtomatik to'lov, SMS-tasdiqlash shu orqali
        # yuboriladi) sozlamalarini QIYMATSIZ (faqat true/false/rejim)
        # ko'rsatadi -- shu orqali Render'dagi ENV noto'g'ri (masalan
        # TEST rejimida qolib ketgan) ekanini tashqi Render panelini
        # ochmasdan tekshirish mumkin.
        "payme_subscribe_configured": payme_subscribe.is_configured(),
        "payme_merchant_id_set": bool(payme_subscribe.PAYME_MERCHANT_ID),
        "payme_test_mode": payme_subscribe.PAYME_TEST_MODE,
        "payme_test_key_set": bool(payme_subscribe.PAYME_TEST_KEY),
        "payme_prod_key_set": bool(payme_subscribe.PAYME_KEY),
    })


@app.route("/api/trigger/<job_name>", methods=["GET"])
def manual_trigger(job_name):
    """Qo'lda sinash uchun (masalan deploy'dan keyin). Haqiqiy jadval
    scheduler.py orqali avtomatik ishlaydi -- bu faqat fallback/debug."""
    if not CRON_SECRET or request.args.get("secret") != CRON_SECRET:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    from scheduler import JOBS
    job = JOBS.get(job_name)
    if not job:
        return jsonify({"ok": False, "error": f"noma'lum job: {job_name}", "available": list(JOBS)}), 400
    result = job()
    return jsonify({"ok": True, "result": result})


def create_app():
    init_db()
    call_analysis.log_model_config()
    if TELEGRAM_TOKEN and not TELEGRAM_WEBHOOK_SECRET:
        threading.Thread(target=_ensure_telegram_webhook_secret_with_retry, daemon=True).start()
    from scheduler import start_scheduler
    start_scheduler(app)
    return app


if __name__ == "__main__":
    application = create_app()
    application.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
