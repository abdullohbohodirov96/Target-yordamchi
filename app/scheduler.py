"""
scheduler.py — Render'da DOIMIY jarayon ichida ishlaydigan fon vazifalar
jadvali (APScheduler). Vercel versiyasidagi tashqi cron-job.org'ga ehtiyoj
QOLMAYDI -- bu yerda jarayon o'chmaydi, shuning uchun jadval to'g'ridan-to'g'ri
shu jarayon ichida ishlaydi.

Jadval (standart, ENV orqali sozlanadi):
  - 07:00 Toshkent -- Payme SUBSCRIBE API orqali OYLIK obuna to'lovini
    kartasi bog'langan kompaniyalardan AVTOMATIK yechib olish (2026-09,
    foydalanuvchi so'rovi: "tolov avtomatik otishi" -- `payme_subscribe.py`
    va `job_payme_autopay()`ga qarang). Kunlik 09:00 admin hisobotidan
    OLDIN ishga tushadi.
  - 08:00 Toshkent -- SINOV (trial) muddati tugashiga 3 kun (yoki kamroq)
    qolgan kompaniyalarga oldindan Telegram ogohlantirishi (2026-09,
    foydalanuvchi so'rovi:
    "to'lov jarayonini yaxshilash" -> "Trial tugashi haqida oldindan
    ogohlantirish" -- `job_trial_expiry_warning()`ga qarang).
  - 09:00 Toshkent -- ADMIN TARGET HISOBOTI (har doim yuboriladi, faqat OpenAI,
    hech qanday action bajarmaydi) -- foydalanuvchi so'ragan "har kuni 9:00"
    talabi aynan shu. **2026-08dan: KECHAGI (o'tgan to'liq kun) natijasi
    bilan** ("bugungi kun" o'rniga -- ertalab bu deyarli bo'sh bo'lardi), va
    kuniga FAQAT BIR MARTA (`kv_store` orqali kunlik "guard" bilan himoyalangan
    -- takroriy/tashqi trigger bo'lsa ham qayta yuborilmaydi).
  - Har soatda -- to'liq audit + avtomatik tuzatish (Targetolog: byudjet
    oshirish/kamaytirish, pause/resume) -- FAQAT diqqatga loyiq narsa bo'lsa
    Telegram'ga yuboradi.
  - Har 4 soatda -- byudjet balansi ogohlantirishi.
  - Har 15 daqiqada -- CPL hard-kill: LLM'siz, deterministik tekshiruv --
    bugungi kunda `cpl_hard_kill_usd` chegarasidan oshgan (yoki hali
    birorta lead kelmasdan ancha xarajat qilingan) FAOL reklamalarni
    DARHOL pauza qiladi (soatlik LLM audit tsiklidan mustaqil, 2026-08,
    foydalanuvchi shikoyati asosida qo'shildi -- `orchestrator.py`dagi
    `enforce_cpl_hard_kill()`ga qarang).
  - Har 15 daqiqada -- Meta Lead Ads'dan yangi lidlarni CRM bazasiga tortish.
  - Har 5 daqiqada -- foydalanuvchi Telegram orqali qo'ygan DOIMIY vazifalarni
    (schedule_on_off: har kuni belgilangan vaqtda avtomatik yoqish/o'chirish,
    schedule_report: qo'shimcha doimiy hisobot vaqti) tekshiradi va bajaradi.
  - 09:00dan 19:00gacha, har 2 soatda -- "Qayta aloqa" (follow-up)
    eslatmasi: bugun yoki muddati o'tgan `Lead.next_contact_at`ga ega
    lidlar haqida shaxsiy Telegram xabari (menejerga, `Manager.
    telegram_user_id` bo'lsa) va "vazifalar guruhi"ga umumiy xulosa --
    menejer harakat qilmaguncha KUN DAVOMIDA QAYTA-QAYTA yuboriladi
    (2026-09, foydalanuvchi so'rovi).
  - 19:30 Toshkent -- shu kun hali hal qilinmagan qayta aloqalar bo'yicha
    ADMINGA alohida eskalatsiya (`job_followup_admin_escalation`).
  - Har 3 soatda -- Instagram Business + Facebook Page uchun SMM statistikasi
    (obunachilar, postlar, qamrov) -- "SMM hisobot" (`/smm`) sahifasi uchun.
  - Har 15 daqiqada -- Instagram DM (Direct) suhbatlarini tortish + uzoq
    vaqt javobsiz qolgan suhbatlarni Telegram'ga ogohlantirish (AI'siz,
    bepul -- `ig_dm_sync.py`).
  - Har 3 soatda -- Instagram DM suhbatlariga gpt-4o-mini bilan lid-sifat
    bahosi (FAQAT yangi xabar kelgan suhbatlar uchun, xarajatni nazorat
    qilish uchun ATAYLAB davriy -- `ig_dm_analysis.py`).
  - 10:00 Toshkent -- Raqobatchilar tahlili: har bir kompaniya uchun
    NAVBATI KELGAN (2 kun yoki undan ko'p tahlil qilinmagan) BITTA
    raqobatchining Meta Ad Library'dagi joriy reklamalari yangilanadi va
    qisqa amaliy hisobot (taklif + AI-taxminiy auditoriya) tayyorlanadi
    (2026-08, keyin 2026-09'da 2 kunlik aylanma tartibga o'tkazildi --
    foydalanuvchi so'rovi).
  - Har 20 daqiqada -- qo'ng'iroq yozuvlarini (Moi Zvonki) sinxronlash,
    "Audio" sahifasi uchun (2026-09: AI tahlil BUTUNLAY olib tashlangan --
    faqat yozuvlarning o'zi/ro'yxati sinxronlanadi, qarang `job_call_sync`).

Telegram guruh xabarlari IKKI turga bo'lingan (2026-08, foydalanuvchi
so'rovi -- "bittasiga to'liq harakatini, bittasiga faqat kunlik hisobotni"):
  - `_full_activity_targets()` (faqat `TELEGRAM_AGENTS_GROUP_ID`) -- soatlik
    audit, byudjet ogohlantirishi, qayta-aloqa xulosasi, raqobatchi tahlili --
    HAMMA faoliyat xabari shu yerga.
  - `_daily_summary_targets()` (`TELEGRAM_AGENTS_GROUP_ID` + `TELEGRAM_REPORT_GROUP_ID`)
    -- FAQAT soat 9:00dagi kunlik admin hisoboti (`job_admin_report`) shu
    ikkalasiga ham boradi; `TELEGRAM_REPORT_GROUP_ID` boshqa hech qanday
    xabar olmaydi.
"""

import os
import logging
import datetime as dt

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.executors.pool import ThreadPoolExecutor as APSchedulerThreadPoolExecutor

import orchestrator
import budget_tracker
import tz_utils
import lead_sync
import call_sync
import smm_sync
import ig_dm_sync
import ig_dm_analysis
import competitor_analytics
import meta_api
import db
import kv_store
import integrations
import plans
import payme_subscribe

logger = logging.getLogger("scheduler")

TIMEZONE = os.environ.get("TIMEZONE", "Asia/Tashkent")

# 2026-09, Item J auditi (🟡 O'RTA, 22-band: "`--threads 4` gunicorn
# sozlamasi tasdiqlanmagan"): tekshirib chiqildi -- APScheduler'ning
# STANDART executor'i (`ThreadPoolExecutor(max_workers=10)`, kutubxona
# ichida O'ZI o'rnatiladi, kod bu yerda hech qanday qiymat bermagan edi)
# eng yomon holatda `render.yaml`dagi gunicorn `--threads 4` bilan
# BIRGALIKDA bir vaqtning o'zida 4+10=14 ta thread'ni bazaga murojaat
# qilishga undashi mumkin edi -- bu `db.py`dagi ulanish puli chegarasiga
# (`pool_size=5 + max_overflow=10 = 15`) juda yaqin, aniq hisoblanmagan
# holat edi (bir nechta cron vazifasi bir xil daqiqada -- masalan
# `*/15` -- bir-biriga to'g'ri kelishi mumkin, 1447-qatorga qarang).
# Endi ANIQ chegara qo'yildi: fon vazifalari bir vaqtning o'zida
# ko'pi bilan shu qadar dona parallel ishlaydi -- 4 (gunicorn thread) +
# 5 (scheduler) = 9, bazadagi 15 ta ulanish chegarasidan XAVFSIZ pastda,
# lekin bir nechta vazifa bir xil daqiqada to'qnashsa ham (masalan
# cpl-hard-kill + lead-sync + ig-dm-sync) hammasi navbatsiz ishlayveradi.
_SCHEDULER_MAX_CONCURRENT_JOBS = 5


def _group_id(env_name: str) -> int | None:
    raw = os.environ.get(env_name)
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        logger.warning("%s noto'g'ri formatda: %r", env_name, raw)
        return None


def _full_activity_targets() -> list[int]:
    """"To'liq harakat" guruhi -- soatlik audit natijalari, byudjet
    ogohlantirishlari, qayta-aloqa xulosasi va HAMMA boshqa faoliyat xabari
    shu YERGA yuboriladi (2026-08, foydalanuvchi so'rovi: "bittasiga to'liq
    bersin harakatini"). Faqat `TELEGRAM_AGENTS_GROUP_ID`. Agar u sozlanmagan
    bo'lsa, eski xulq-atvorga mos ravishda `TELEGRAM_REPORT_GROUP_ID`ga yoki
    (u ham bo'lmasa) foydalanuvchi Telegram'da /start bosgan shaxsiy chatga
    tushib qoladi -- hech qayerga yuborilmay qolib ketmasligi uchun."""
    agents_id = _group_id("TELEGRAM_AGENTS_GROUP_ID")
    if agents_id is not None:
        return [agents_id]
    report_id = _group_id("TELEGRAM_REPORT_GROUP_ID")
    if report_id is not None:
        return [report_id]
    chat_id = budget_tracker.get_notify_chat_id()
    return [chat_id] if chat_id is not None else []


def _daily_summary_targets() -> list[int]:
    """Har kuni soat 9:00dagi ADMIN HISOBOTI ikkala guruhga ham boradi --
    "to'liq harakat" guruhiga (u baribir hammasini ko'radi) VA alohida
    "faqat kunlik hisobot" guruhiga (2026-08, foydalanuvchi so'rovi:
    "bittasiga faqat kunlik hisobotni bersin, boshqasi kerak emas" --
    ya'ni bu ikkinchi guruh SOATLIK audit/qayta-aloqa/byudjet xabarlarini
    UMUMAN olmaydi, faqat shu funksiya orqali kunlik hisobotni oladi)."""
    targets = []
    for env_name in ("TELEGRAM_AGENTS_GROUP_ID", "TELEGRAM_REPORT_GROUP_ID"):
        gid = _group_id(env_name)
        if gid is not None and gid not in targets:
            targets.append(gid)
    if targets:
        return targets
    chat_id = budget_tracker.get_notify_chat_id()
    return [chat_id] if chat_id is not None else []


def _tg_send(chat_id: int, text: str) -> dict:
    """Xabar yuboradi va natijani qaytaradi: {"ok": bool, "error": str|None}.
    MUHIM (bug fix): avval Telegram'ning o'zi rad etsa (masalan "chat not
    found" -- bot guruhga qo'shilmagan, yoki ID noto'g'ri formatda) HECH
    QAYERDA ko'rinmasdi -- kod hech qanday exception ko'tarmasdi, shunchaki
    jim qolardi. Endi natija chaqiruvchiga (job_admin_report va h.k.) va
    log'ga aniq qaytariladi."""
    import requests
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        logger.error("TELEGRAM_BOT_TOKEN yo'q -- xabar yuborilmadi")
        return {"ok": False, "error": "TELEGRAM_BOT_TOKEN yo'q"}
    api = f"https://api.telegram.org/bot{token}"
    last_error = None
    for i in range(0, len(text), 4000):
        try:
            r = requests.post(f"{api}/sendMessage", json={"chat_id": chat_id, "text": text[i:i + 4000]}, timeout=20)
            body = r.json()
            if not body.get("ok"):
                last_error = body.get("description", str(body))
                logger.error("Telegram sendMessage rad etdi (chat_id=%s): %s", chat_id, body)
        except Exception as e:
            last_error = str(e)
            logger.exception("Telegramga xabar yuborishda xatolik (chat_id=%s)", chat_id)
    return {"ok": last_error is None, "error": last_error}


def _mark_meta_reauth_required(company_id: "int | None") -> None:
    """2026-09, Item J xavfsizlik auditi (🟠 YUQORI, 10-band: "Token muddati
    tugashi (kod 190) faqat CAPI orqali aniqlanadi"): ILGARI `is_token_expired_error()`
    FAQAT CAPI (Conversions API) yo'lida (`meta_events.py`) va qo'lda "Test"
    tugmasida (`app.py`) tekshirilardi -- ASOSIY Meta Ads o'qish/yozish yo'li
    (har soatlik AI audit tsikli, `job_watch_cycle` -> `gather_data`) token
    eskirganini UMUMAN aniqlamas edi: foydalanuvchi shunchaki HAR SOATDA bir
    xil umumiy "xatolik" xabarini olardi, `/connect-accounts` sahifasidagi
    "qayta ulash" bannerini esa hech qachon ko'rmasdi.

    Bu yordamchi funksiya `Company.meta_integration_status`ni
    `"reauth_required"`ga o'rnatadi (best-effort -- bazaga yozishda xato
    bo'lsa ham, chaqiruvchi tsiklni davom ettiraveradi)."""
    if company_id is None:
        return
    session = db.get_session()
    try:
        with db.unscoped():
            c = session.get(db.Company, company_id)
            if c is not None and c.meta_integration_status != "reauth_required":
                c.meta_integration_status = "reauth_required"
                session.commit()
    except Exception:
        logger.exception("meta_integration_status='reauth_required' deb belgilashda xato (company_id=%s)", company_id)
    finally:
        session.close()


_ADMIN_REPORT_GUARD_KEY = "admin_report_last_sent_date"


class _AdminReportCompanyCreds:
    """`orchestrator.build_admin_report(company=...)`ga uzatish uchun yengil
    obyekt -- `orchestrator._CplCompanyCreds`/`lead_sync._CompanyCreds` bilan
    bir xil naqsh (session yopilgandan keyin ham xavfsiz ishlatish uchun,
    to'liq ORM qatori shart emas)."""
    def __init__(self, id, name, meta_access_token, meta_ad_account_id):
        self.id = id
        self.name = name
        self._meta_access_token_plain = meta_access_token
        self.meta_ad_account_id = meta_ad_account_id

    def get_meta_access_token(self) -> "str | None":
        return self._meta_access_token_plain


def job_admin_report() -> dict:
    """Har kuni 09:00 (Toshkent) -- KECHAGI kunning TO'LIQ (24 soatlik)
    natijasini beradi, "bugungi kun" emas (2026-08, foydalanuvchi so'rovi:
    "shunaqa hisobotni bir kun oldingi kunnikini bersin" -- ertalab soat
    9da "bugungi kun" statistikasi deyarli bo'sh bo'ladi, chunki kun endigina
    boshlangan, kechagi to'liq kun esa haqiqiy manzarani ko'rsatadi).

    MUHIM (kuniga FAQAT BIR MARTA): agar bu funksiya bir kunda ikkinchi marta
    chaqirilsa (masalan eski tashqi cron-job.org sozlamasi hali ham qolib
    ketgan, yoki qayta-deploy paytida ikki marta ishga tushib qolsa) --
    "boshqa avtomatik bermasin" talabiga ko'ra, ikkinchi chaqiruv JIM
    o'tkazib yuboriladi, xabar QAYTA yuborilmaydi (kompaniya-bo'yicha
    alohida "guard" kaliti bilan).

    2026-09, multi-tenant (foydalanuvchi so'rovi: "endi bir necha kompaniya
    bor, bot ulansa gruppaga ham adashib ketmasin, har kuni ertalab 9da
    aniq ko'rsatsin"): ILGARI bu funksiya FAQAT platforma egasining (Company
    #1) hisobini, global ENV o'zgaruvchilaridan hisoblab, `_daily_summary_
    targets()`dagi (global, ENV'da qattiq yozilgan) guruh(lar)ga yuborardi
    -- qolgan HAMMA kompaniya HECH QANDAY kunlik hisobot OLMAS edi. Endi:
      1. Platforma egasi uchun -- ESKI xatti-harakat, O'ZGARISHSIZ (orqaga
         moslik uchun) -- `_daily_summary_targets()`ga.
      2. `meta_ad_account_id`+`meta_access_token`+`telegram_group_id`
         ulagan HAR BIR BOSHQA (faol) kompaniya uchun -- ALOHIDA, O'Z Meta
         hisobidan hisoblangan hisobot, FAQAT O'ZINING `telegram_group_id`
         guruhiga (`enforce_cpl_hard_kill_all_companies()` bilan bir xil
         xavfsizlik naqshi -- boshqa kompaniyaning ma'lumoti begona
         guruhga sizib chiqmasligi kerak). Guruhini hali sozlamagan
         kompaniyaga hisobot shunchaki YUBORILMAYDI (xato emas)."""
    now = tz_utils.now_local()  # Toshkent = UTC+5
    today_str = now.strftime("%Y-%m-%d")
    yesterday = now - dt.timedelta(days=1)
    results: dict = {}

    # 1) Platforma egasi -- eski, global xatti-harakat.
    owner_targets = _daily_summary_targets()
    if not owner_targets:
        results["owner"] = "hisobot yuboriladigan chat yo'q"
    elif kv_store.get_json(_ADMIN_REPORT_GUARD_KEY) == today_str:
        results["owner"] = f"bugun ({today_str}) allaqachon yuborilgan -- qayta yuborilmadi"
    else:
        try:
            report = orchestrator.build_admin_report(
                yesterday.strftime("%d.%m.%Y"), now.strftime("%H:%M"),
                "Kechagi kun uchun to'liq yakuniy hisobot",
                insight_kwargs={"date_preset": "yesterday"},
            )
        except Exception as e:
            logger.exception("Admin hisobot xatosi (platforma egasi)")
            # XAVFSIZLIK (2026-09 audit, item 11): xabar TELEGRAM guruhiga
            # to'g'ridan-to'g'ri ketadi -- `safe_error_message()` xom (masalan
            # tarmoq/proxy) xato matnidagi token-tashuvchi URL'ni chiqarmaydi.
            safe_msg = meta_api.safe_error_message(e)
            for cid in owner_targets:
                _tg_send(cid, f"⚠️ Kunlik hisobotni tayyorlashda xatolik: {safe_msg}")
            results["owner"] = f"xato: {safe_msg}"
        else:
            send_results = {cid: _tg_send(cid, report) for cid in owner_targets}
            kv_store.set_json(_ADMIN_REPORT_GUARD_KEY, today_str)
            results["owner"] = (
                f"yuborildi -> {owner_targets}" if all(r["ok"] for r in send_results.values())
                else f"URINISH QILINDI, lekin ba'zilari rad etildi: {send_results}"
            )

    # 2) Boshqa har bir Meta ulagan, o'z Telegram guruhini sozlagan kompaniya.
    default_company_id = db.get_default_company_id()
    session = db.get_session()
    try:
        with db.unscoped():
            rows = (
                session.query(db.Company)
                .filter(
                    db.Company.meta_ad_account_id.isnot(None),
                    db.Company.meta_access_token.isnot(None),
                    db.Company.telegram_group_id.isnot(None),
                    db.company_paid_up_clause(),
                    db.Company.id != default_company_id,
                )
                .all()
            )
            companies = [
                {
                    "id": c.id, "name": c.name, "meta_access_token": c.get_meta_access_token(),
                    "meta_ad_account_id": c.meta_ad_account_id, "telegram_group_id": c.telegram_group_id,
                }
                for c in rows
            ]
    finally:
        session.close()

    for c in companies:
        guard_key = f"{_ADMIN_REPORT_GUARD_KEY}:{c['id']}"
        if kv_store.get_json(guard_key) == today_str:
            results[c["id"]] = f"bugun ({today_str}) allaqachon yuborilgan"
            continue
        try:
            chat_id = int(c["telegram_group_id"])
        except (TypeError, ValueError):
            results[c["id"]] = "telegram_group_id noto'g'ri formatda -- o'tkazib yuborildi"
            continue

        fake_company = _AdminReportCompanyCreds(
            id=c["id"], name=c["name"],
            meta_access_token=c["meta_access_token"], meta_ad_account_id=c["meta_ad_account_id"],
        )
        try:
            report = orchestrator.build_admin_report(
                yesterday.strftime("%d.%m.%Y"), now.strftime("%H:%M"),
                "Kechagi kun uchun to'liq yakuniy hisobot",
                insight_kwargs={"date_preset": "yesterday"},
                company=fake_company,
            )
        except Exception as e:
            logger.exception("Admin hisobot xatosi (kompaniya '%s', id=%s)", c["name"], c["id"])
            safe_msg = meta_api.safe_error_message(e)
            _tg_send(chat_id, f"⚠️ Kunlik hisobotni tayyorlashda xatolik: {safe_msg}")
            results[c["id"]] = f"xato: {safe_msg}"
            continue

        send_result = _tg_send(chat_id, report)
        kv_store.set_json(guard_key, today_str)
        results[c["id"]] = "yuborildi" if send_result["ok"] else f"URINISH QILINDI, lekin rad etildi: {send_result}"

    return results


_LEAD_QUALITY_GUARD_KEY = "lead_quality_report_last_sent_date"
LEAD_QUALITY_REPORT_HOUR = int(os.environ.get("LEAD_QUALITY_REPORT_HOUR", "20") or 20)


def job_lead_quality_report() -> dict:
    """2026-10, foydalanuvchi so'rovi: "lid sifatini menga har kuni hisobot
    qilib berib tursin -- bugun buncha lid tushdi, buncha sifatli, buncha
    sifatsiz, aniq son bilan". Har kuni kechqurun (standart 20:00 Toshkent,
    `LEAD_QUALITY_REPORT_HOUR`) BUGUN tushgan lidlar bo'yicha aniq sonlar.
    Meta ulanmagan (faqat CRM) kompaniyalarga ham yuboriladi. Har kompaniya
    FAQAT o'z guruhiga; kuniga bir marta (guard kaliti bilan)."""
    import lead_notify
    today = tz_utils.today_local()
    today_str = today.isoformat()
    default_company_id = db.get_default_company_id()
    session = db.get_session()
    try:
        with db.unscoped():
            rows = session.query(db.Company).filter(db.Company.is_active.is_(True), db.company_paid_up_clause()).all()
            companies = [{"id": c.id, "name": c.name, "group": c.telegram_group_id} for c in rows]
    finally:
        session.close()

    results: dict = {}
    for c in companies:
        if c["id"] == default_company_id:
            targets = _daily_summary_targets()
        else:
            try:
                targets = [int(c["group"])] if c["group"] else []
            except (TypeError, ValueError):
                targets = []
        if not targets:
            results[c["id"]] = "guruh ulanmagan -- o'tkazib yuborildi"
            continue
        guard_key = f"{_LEAD_QUALITY_GUARD_KEY}:{c['id']}"
        if kv_store.get_json(guard_key) == today_str:
            results[c["id"]] = "bugun allaqachon yuborilgan"
            continue
        try:
            text = lead_notify.build_lead_quality_report(c["id"], today)
        except Exception as e:  # noqa: BLE001
            logger.exception("Lid sifati hisoboti xatosi (company_id=%s)", c["id"])
            results[c["id"]] = f"xato: {type(e).__name__}"
            continue
        sends = [_tg_send(t, text) for t in targets]
        kv_store.set_json(guard_key, today_str)
        results[c["id"]] = "yuborildi" if all(r["ok"] for r in sends) else f"rad etildi: {sends}"
    return results


_PAYME_AUTOPAY_LOOKAHEAD_DAYS = 1   # muddat tugashidan necha kun OLDIN urinib ko'radi
_PAYME_AUTOPAY_RETRY_GRACE_DAYS = 3  # muddat o'tgach ham necha kun QAYTA urinadi (kartani darhol bloklamaslik uchun)


def job_payme_autopay() -> dict:
    """Har kuni -- Payme SUBSCRIBE API orqali OYLIK obuna to'lovini
    AVTOMATIK kartadan yechib oladi (2026-09, foydalanuvchi so'rovi:
    "tolov avtomatik otishi uchun ... tolov otkanini tekshirib boladigan
    qilish").

    Kimlar tekshiriladi: kartasi bog'langan (`payme_card_token`), avtoto'lov
    yoqilgan (`payme_autopay_enabled`), pullik tarifda (trial emas) va
    muddati (`paid_until`) LOOKAHEAD kun ichida tugaydigan (yoki
    allaqachon tugagan, lekin RETRY_GRACE kun ichida hali) HAR BIR FAOL
    kompaniya. Platforma egasining o'z kompaniyasi (`get_default_company_id()`)
    HAR DOIM chetlab o'tiladi -- u karta orqali emas.

    Idempotentlik: har bir `billing_period_start` (= urinish paytidagi
    `paid_until`) uchun FAQAT bitta `PaymeReceipt` yaratiladi -- funksiya
    kuniga bir necha marta ishga tushsa ham (yoki qayta-deploy paytida
    ikki marta chaqirilsa ham) mijozdan IKKI MARTA pul yechib olinmaydi
    ("paid"/"pending" holatidagi mavjud receipt bo'lsa o'tkazib yuboriladi;
    "failed" holat esa GRACE davri ichida QAYTA urinishga ochiq qoladi)."""
    if not payme_subscribe.is_configured():
        return {"_": "Payme sozlanmagan (PAYME_MERCHANT_ID/PAYME_KEY yo'q) -- o'tkazib yuborildi"}

    now = dt.datetime.utcnow()
    window_end = now + dt.timedelta(days=_PAYME_AUTOPAY_LOOKAHEAD_DAYS)
    grace_start = now - dt.timedelta(days=_PAYME_AUTOPAY_RETRY_GRACE_DAYS)
    default_company_id = db.get_default_company_id()
    results: dict = {}

    session = db.get_session()
    try:
        with db.unscoped():
            rows = (
                session.query(db.Company)
                .filter(
                    db.Company.payme_card_token.isnot(None),
                    db.Company.payme_autopay_enabled.is_(True),
                    db.Company.plan != "trial",
                    db.Company.is_active.is_(True),
                    db.Company.id != default_company_id,
                    db.Company.paid_until.isnot(None),
                    db.Company.paid_until <= window_end,
                    db.Company.paid_until >= grace_start,
                )
                .all()
            )
            targets = [
                {
                    "id": c.id, "name": c.name, "plan": c.plan,
                    "card_token": c.get_payme_card_token(),
                    "telegram_group_id": c.telegram_group_id,
                    "paid_until": c.paid_until,
                }
                for c in rows
            ]
    finally:
        session.close()

    for t in targets:
        plan_def = plans.get_plan(t["plan"])
        if not plan_def.price_usd:
            results[t["id"]] = "narxsiz tarif -- o'tkazib yuborildi"
            continue
        if not t["card_token"]:
            results[t["id"]] = "karta tokeni o'qib bo'lmadi -- o'tkazib yuborildi"
            continue
        period_start = t["paid_until"]

        session = db.get_session()
        try:
            with db.unscoped():
                already = (
                    session.query(db.PaymeReceipt)
                    .filter_by(company_id=t["id"], billing_period_start=period_start)
                    .filter(db.PaymeReceipt.status.in_(["paid", "pending"]))
                    .first()
                )
                if already:
                    results[t["id"]] = f"bu davr uchun allaqachon urinilgan (receipt #{already.id}, status={already.status})"
                    continue

                amount_tiyin = payme_subscribe.usd_to_tiyin(plan_def.price_usd)
                receipt_row = db.PaymeReceipt(
                    company_id=t["id"], plan_key=t["plan"], amount_tiyin=amount_tiyin,
                    billing_period_start=period_start, status="pending",
                )
                session.add(receipt_row)
                session.commit()
                receipt_row_id = receipt_row.id
        finally:
            session.close()

        try:
            order_id = f"RPX-{t['id']:04d}-{period_start.strftime('%Y%m%d')}"
            receipt = payme_subscribe.create_receipt(
                amount_tiyin, order_id, f"Replix -- \"{plan_def.name}\" tarifi (oylik obuna)",
            )
            paid = payme_subscribe.pay_receipt(receipt["id"], t["card_token"])
            charge_ok = bool(paid.get("pay_time"))
            error_text = None
        except payme_subscribe.PaymeSubscribeError as e:
            charge_ok = False
            error_text = str(e)
            paid = {"id": None}

        session = db.get_session()
        try:
            with db.unscoped():
                row = session.get(db.PaymeReceipt, receipt_row_id)
                row.payme_receipt_id = paid.get("id")
                row.status = "paid" if charge_ok else "failed"
                row.error_message = error_text
                if charge_ok:
                    row.paid_at = dt.datetime.utcnow()
                    c = session.get(db.Company, t["id"])
                    base = c.paid_until if (c.paid_until and c.paid_until > now) else now
                    c.paid_until = base + dt.timedelta(days=30)
                session.commit()
        finally:
            session.close()

        if t["telegram_group_id"]:
            try:
                chat_id = int(t["telegram_group_id"])
            except (TypeError, ValueError):
                chat_id = None
            if chat_id:
                if charge_ok:
                    _tg_send(
                        chat_id,
                        f"✅ \"{plan_def.name}\" tarifi uchun ${plan_def.price_usd} avtomatik to'lov "
                        f"muvaffaqiyatli o'tdi -- hisobingiz yana 30 kunga uzaytirildi.",
                    )
                else:
                    # 2026-09, foydalanuvchi so'rovi ("to'lov jarayonini
                    # yaxshilash" -- muvaffaqiyatsiz to'lovda aniqroq/
                    # kuchliroq eslatma): ILGARI har bir muvaffaqiyatsiz
                    # urinishda BIR XIL, "yumshoq" ogohlantirish ketardi, va
                    # GRACE muddati (3 kun) tugab, kompaniya bu funktsiya
                    # ro'yxatidan tushib qolganda (keyingi bo'limga qarang)
                    # HECH QANDAY yakuniy xabar yuborilmasdi -- mijoz nega
                    # to'satdan saytga kira olmay qolganini bilmasdi. Endi
                    # GRACE davrining SO'NGGI kunida alohida, aniqroq
                    # "obuna to'xtatiladi" xabari yuboriladi.
                    is_final_attempt = t["paid_until"] <= now - dt.timedelta(days=_PAYME_AUTOPAY_RETRY_GRACE_DAYS - 1)
                    if is_final_attempt:
                        _tg_send(
                            chat_id,
                            f"🛑 \"{plan_def.name}\" tarifi uchun avtomatik to'lov {_PAYME_AUTOPAY_RETRY_GRACE_DAYS} "
                            f"kun ketma-ket AMALGA OSHMADI{f' (sabab: {error_text})' if error_text else ''}. "
                            f"Bu SO'NGGI urinish edi -- obunangiz TO'XTATILADI va saytga kirish yopiladi.\n\n"
                            f"Iltimos, https://replix.uz/tolov sahifasida kartangizni yangilang yoki "
                            f"boshqa usulda to'lang -- to'lov tushishi bilan kirish darhol tiklanadi.",
                        )
                    else:
                        _tg_send(
                            chat_id,
                            f"⚠️ \"{plan_def.name}\" tarifi uchun avtomatik to'lov AMALGA OSHMADI"
                            f"{f': {error_text}' if error_text else ''}.\n\n"
                            f"Iltimos, /tolov sahifasida kartangizni tekshiring yoki yangilang.",
                        )
        results[t["id"]] = "to'landi" if charge_ok else f"to'lanmadi: {error_text}"

    return results


_TRIAL_WARNING_DAYS_BEFORE = 3  # sinov muddati tugashiga necha kun qolganda ogohlantiriladi


def job_trial_expiry_warning() -> dict:
    """Har kuni -- sinov (`trial`) muddati tugashiga
    `_TRIAL_WARNING_DAYS_BEFORE` kun (yoki kamroq) qolgan HAR BIR faol
    kompaniyaga BIR MARTA (har bir aniq `paid_until` qiymati uchun) Telegram
    orqali ogohlantirish yuboradi.

    2026-09, foydalanuvchi so'rovi ("to'lov jarayonini yaxshilash" ->
    "Trial tugashi haqida oldindan ogohlantirish"): ILGARI sinov muddati
    tugashi haqida HECH QANDAY oldindan xabar yo'q edi -- mijoz buni FAQAT
    muddat tugab, saytga kira olmay qolgandan keyin (`_enforce_subscription`
    orqali) bilardi. Endi muddat tugashidan oldin ogohlantiriladi, to'lov
    sahifasiga havola bilan.

    Kimga yuboriladi: birinchi navbatda O'SHA kompaniyaning admin(lar)i
    (`Manager.telegram_user_id`, ular botga shaxsiy `/start` bosgan bo'lsa)
    -- bu ogohlantirish shaxsiy, guruh emas. Hech qaysi admin botga
    ulanmagan bo'lsa, kompaniyaning umumiy Telegram guruhiga (bo'lsa)
    tushadi. Ikkalasi ham yo'q bo'lsa -- yuborilmaydi (xato emas, natijada
    qayd etiladi), chunki hozircha email yuborish infratuzilmasi yo'q.

    Idempotentlik: `kv_store`da `trial_warn_sent:<company_id>:<paid_until>`
    kaliti bilan -- xuddi shu muddat uchun ikkinchi marta yuborilmaydi (agar
    admin keyinroq to'lov qilib `paid_until`ni uzaytirsa/yangilasa, YANGI
    qiymat uchun ogohlantirish yana ishlaydi -- masalan tarifni o'zgartirib,
    keyin yana sinovga qaytarilsa)."""
    now = dt.datetime.utcnow()
    warn_before = now + dt.timedelta(days=_TRIAL_WARNING_DAYS_BEFORE)
    default_company_id = db.get_default_company_id()
    results: dict = {}

    session = db.get_session()
    try:
        with db.unscoped():
            rows = (
                session.query(db.Company)
                .filter(
                    db.Company.plan == "trial",
                    db.Company.is_active.is_(True),
                    db.Company.id != default_company_id,
                    db.Company.paid_until.isnot(None),
                    db.Company.paid_until <= warn_before,
                    db.Company.paid_until >= now,
                )
                .all()
            )
            targets = []
            for c in rows:
                admin_chat_id = None
                admin = (
                    session.query(db.Manager)
                    .filter_by(company_id=c.id, role="admin", is_active=True)
                    .filter(db.Manager.telegram_user_id.isnot(None))
                    .first()
                )
                if admin and admin.telegram_user_id:
                    admin_chat_id = admin.telegram_user_id
                targets.append({
                    "id": c.id, "name": c.name, "paid_until": c.paid_until,
                    "admin_chat_id": admin_chat_id, "telegram_group_id": c.telegram_group_id,
                })
    finally:
        session.close()

    for t in targets:
        guard_key = f"trial_warn_sent:{t['id']}:{t['paid_until'].isoformat()}"
        if kv_store.get_json(guard_key):
            results[t["id"]] = "bu muddat uchun allaqachon ogohlantirilgan"
            continue

        days_left = max(0, (t["paid_until"] - now).days)
        chat_id_raw = t["admin_chat_id"] or t["telegram_group_id"]
        if not chat_id_raw:
            results[t["id"]] = "Telegram bog'lanmagan -- ogohlantirish yuborilmadi"
            continue
        try:
            chat_id = int(chat_id_raw)
        except (TypeError, ValueError):
            results[t["id"]] = "Telegram ID noto'g'ri formatda"
            continue

        message = (
            f"⏳ \"{t['name']}\" kompaniyasining bepul sinov muddati "
            f"{days_left} kundan keyin ({t['paid_until'].strftime('%d.%m.%Y')}) tugaydi.\n\n"
            f"Ishlashda davom etish uchun https://replix.uz/tariflar sahifasidan "
            f"tarif tanlab, to'lovni oldindan amalga oshiring -- aks holda muddat "
            f"tugagach saytga kirish vaqtincha yopiladi."
        )
        send_result = _tg_send(chat_id, message)
        if send_result["ok"]:
            kv_store.set_json(guard_key, {"sent_at": now.isoformat()})
            results[t["id"]] = f"yuborildi -> {chat_id}"
        else:
            results[t["id"]] = f"URINISH QILINDI, lekin rad etildi: {send_result}"

    return results


class _WatchCycleCompanyCreds:
    """`orchestrator.run_daily_cron_report(company=...)`ga uzatish uchun
    yengil obyekt -- boshqa job_*'lardagi (`_AdminReportCompanyCreds`,
    `orchestrator._CplCompanyCreds`) bilan bir xil naqsh."""
    def __init__(self, id, name, meta_access_token, meta_ad_account_id, meta_page_id):
        self.id = id
        self.name = name
        self._meta_access_token_plain = meta_access_token
        self.meta_ad_account_id = meta_ad_account_id
        self.meta_page_id = meta_page_id

    def get_meta_access_token(self) -> "str | None":
        return self._meta_access_token_plain


def job_watch_cycle() -> dict:
    """Har soatning 5-daqiqasida -- to'liq AI audit + avtomatik tuzatish
    (Targetolog: byudjet oshirish/kamaytirish, pause/resume va h.k.).

    2026-09, multi-tenant + opt-in (foydalanuvchi so'rovi: "barchada bu
    narsa bo'lsin, lekin ulanayotganda, ya'ni dostuplar olinsin, yoqsin
    o'zi odam. agar yoqsa, o'zi o'chirib pauzalarni berib yursin. agar
    yoqilmasa, yoqmasin o'zi"): ILGARI bu funksiya FAQAT platforma egasi
    (Company #1) uchun, global ENV o'zgaruvchilaridan ishlardi -- qolgan
    HAMMA kompaniya bu avtomatik audit/tuzatishdan UMUMAN foydalana olmasdi.
    Endi:
      1. Platforma egasi uchun -- ESKI xatti-harakat, O'ZGARISHSIZ (orqaga
         moslik uchun) -- `_full_activity_targets()`ga.
      2. Meta ulagan (`meta_ad_account_id`+`meta_access_token`), o'z
         Telegram guruhini sozlagan (`telegram_group_id`) VA bu funksiyani
         ANIQ o'zi YOQQAN (`Company.is_auto_watch_enabled()` -- standart
         holati O'CHIQ, admin Sozlamalar sahifasidan o'zi yoqishi kerak)
         har bir boshqa faol kompaniya uchun -- ALOHIDA, O'Z Meta hisobidan
         audit, FAQAT O'ZINING guruhiga (boshqa kompaniyaning ma'lumoti
         begona guruhga sizib chiqmasligi uchun -- xuddi
         `enforce_cpl_hard_kill_all_companies()`/`job_admin_report()`dagi
         bir xil xavfsizlik naqshi).

    Qaytaradi: {"owner": <matn>, <company_id>: <matn>, ...}."""
    if not meta_api.ads_management_enabled():
        return {"skipped": "reklama boshqaruvi o'chirilgan (META_ADS_MANAGEMENT)"}
    results: dict = {}
    # Xato yo'lida (`_mark_meta_reauth_required`) ham kerak -- shuning uchun
    # ENG BOSHIDA (ilgari pastda edi -> UnboundLocalError).
    default_company_id = db.get_default_company_id()

    # 1) Platforma egasi -- eski, global xatti-harakat.
    owner_targets = _full_activity_targets()
    try:
        report = orchestrator.run_daily_cron_report(dry_run=False)
    except Exception as e:
        logger.exception("Kuzatuv tsikli xatosi (platforma egasi)")
        safe_msg = meta_api.safe_error_message(e)
        if meta_api.is_token_expired_error(e):
            _mark_meta_reauth_required(default_company_id)
            msg = (
                "🔑 Meta hisobingizga ulanish muddati tugagan (yoki bekor qilingan) -- "
                "avtomatik audit/tuzatish TO'XTATILDI. Iltimos, \"Hisoblarni ulash\" "
                "sahifasidan Facebook orqali QAYTA ULANING."
            )
        else:
            msg = f"⚠️ Avtomatik audit/tuzatish tsiklida xatolik: {safe_msg}"
        for cid in owner_targets:
            _tg_send(cid, msg)
        results["owner"] = f"xato: {safe_msg}"
    else:
        if report is None:
            results["owner"] = "diqqatga loyiq narsa yo'q"
        else:
            for cid in owner_targets:
                _tg_send(cid, "\U0001F440 Avtomatik audit natijasi:\n\n" + report)
            results["owner"] = f"yuborildi -> {owner_targets}"

    # 2) Boshqa har bir Meta ulagan, guruhini sozlagan VA bu funksiyani
    #    o'zi yoqqan kompaniya.
    session = db.get_session()
    try:
        with db.unscoped():
            rows = (
                session.query(db.Company)
                .filter(
                    db.Company.meta_ad_account_id.isnot(None),
                    db.Company.meta_access_token.isnot(None),
                    db.Company.telegram_group_id.isnot(None),
                    db.company_paid_up_clause(),
                    db.Company.id != default_company_id,
                )
                .all()
            )
            companies = [
                {
                    "id": c.id, "name": c.name, "meta_access_token": c.get_meta_access_token(),
                    "meta_ad_account_id": c.meta_ad_account_id, "meta_page_id": c.meta_page_id,
                    "telegram_group_id": c.telegram_group_id,
                    "auto_watch_enabled": c.is_auto_watch_enabled(),
                }
                for c in rows
            ]
    finally:
        session.close()

    for c in companies:
        if not c["auto_watch_enabled"]:
            continue
        try:
            chat_id = int(c["telegram_group_id"])
        except (TypeError, ValueError):
            results[c["id"]] = "telegram_group_id noto'g'ri formatda -- o'tkazib yuborildi"
            continue

        fake_company = _WatchCycleCompanyCreds(
            id=c["id"], name=c["name"], meta_access_token=c["meta_access_token"],
            meta_ad_account_id=c["meta_ad_account_id"], meta_page_id=c["meta_page_id"],
        )
        try:
            report = orchestrator.run_daily_cron_report(dry_run=False, company=fake_company)
        except Exception as e:
            logger.exception("Kuzatuv tsikli xatosi (kompaniya '%s', id=%s)", c["name"], c["id"])
            safe_msg = meta_api.safe_error_message(e)
            if meta_api.is_token_expired_error(e):
                _mark_meta_reauth_required(c["id"])
                _tg_send(
                    chat_id,
                    "🔑 Meta hisobingizga ulanish muddati tugagan (yoki bekor qilingan) -- "
                    "avtomatik audit/tuzatish TO'XTATILDI. Iltimos, \"Hisoblarni ulash\" "
                    "sahifasidan Facebook orqali QAYTA ULANING.",
                )
            else:
                _tg_send(chat_id, f"⚠️ Avtomatik audit/tuzatish tsiklida xatolik: {safe_msg}")
            results[c["id"]] = f"xato: {safe_msg}"
            continue

        if report is None:
            results[c["id"]] = "diqqatga loyiq narsa yo'q"
        else:
            send_result = _tg_send(chat_id, "\U0001F440 Avtomatik audit natijasi:\n\n" + report)
            results[c["id"]] = "yuborildi" if send_result["ok"] else f"URINISH QILINDI, lekin rad etildi: {send_result}"

    return results


def job_budget_check() -> str:
    try:
        alert = budget_tracker.check_and_alert()
    except Exception as e:
        logger.exception("Byudjet tekshiruvida xatolik")
        return f"xato: {e}"
    if alert:
        _tg_send(alert["chat_id"], alert["message"])
        return "ogohlantirish yuborildi"
    return "hammasi joyida"


def job_cpl_hard_kill() -> dict:
    """Har 15 daqiqada -- CPL hard-kill deterministik (LLM'siz) tekshiruvi
    (`orchestrator.enforce_cpl_hard_kill`). Soatlik LLM audit tsiklidan
    (`job_watch_cycle`) BUTUNLAY MUSTAQIL, ancha tezroq ishlaydigan
    xavfsizlik qatlami (2026-08, foydalanuvchi shikoyati: "cpl kottalashib
    ketvoti targetni ochirmayapti hech narsa qimayapti kech qivoti" --
    LLM soatlik tsiklda `last_7d` o'rtachasiga qarab xulosa chiqargani
    uchun bitta kunlik keskin sakrash "yuvilib" ketishi mumkin edi).

    2026-09, multi-tenant (foydalanuvchi so'rovi: "har bir kompaniya o'z
    reklama hisobi bo'yicha nazorat qilinsin, o'z guruhiga xabar borsin"):
    endi `meta_ad_account_id`/`meta_access_token` ulagan HAR BIR kompaniya
    bo'yicha aylanadi (`orchestrator.enforce_cpl_hard_kill_all_companies()`)
    -- eski yagona (global) akkaunt tekshiruvi o'rniga. Har bir
    kompaniyaning pauza/xato xabari FAQAT o'sha kompaniyaning O'Z
    `Company.telegram_group_id`siga yuboriladi -- platforma egasining
    umumiy `_full_activity_targets()` guruhiga EMAS (`job_ig_dm_sync` bilan
    bir xil xavfsizlik naqshi: boshqa kompaniyaning xarajat/reklama
    ma'lumoti begona Telegram guruhiga chiqib ketmasligi kerak). Kompaniya
    o'z guruhini hali sozlamagan bo'lsa xabar shunchaki YUBORILMAYDI."""
    if not meta_api.ads_management_enabled():
        return {"skipped": "reklama boshqaruvi o'chirilgan (META_ADS_MANAGEMENT)"}
    try:
        overall = orchestrator.enforce_cpl_hard_kill_all_companies()
    except Exception as e:
        logger.exception("CPL hard-kill tekshiruvida kutilmagan xatolik")
        return {"error": str(e)}

    for company_id, result in (overall.get("per_company") or {}).items():
        paused = result.get("paused") or []
        warned = result.get("warned") or []
        errors = result.get("errors") or []
        # 2026-10-01 (audit): token eskirsa xato har 15 daqiqada (kuniga 96
        # marta) guruhga ketardi. Endi bir xil xato 6 soatda BIR marta.
        if errors and not paused and not warned:
            err_key = f"cpl_hard_kill_error_notified:{company_id}"
            last = kv_store.get_json(err_key, default=None)
            if isinstance(last, dict) and last.get("text") == errors[0] and (dt.datetime.utcnow().timestamp() - float(last.get("at") or 0)) < 6 * 3600:
                errors = []
            else:
                kv_store.set_json(err_key, {"text": errors[0], "at": dt.datetime.utcnow().timestamp()})
        if not paused and not errors and not warned:
            continue

        chat_id = None
        session = db.get_session()
        try:
            with db.unscoped():
                company = session.query(db.Company).get(company_id)
            raw_group_id = getattr(company, "telegram_group_id", None) if company else None
        finally:
            session.close()
        if raw_group_id:
            try:
                chat_id = int(raw_group_id)
            except (TypeError, ValueError):
                logger.warning("Company id=%s telegram_group_id noto'g'ri formatda: %r", company_id, raw_group_id)
        if chat_id is None:
            # Kompaniya o'z Telegram guruhini hali sozlamagan -- boshqa
            # kompaniyaning guruhiga "sizib chiqmasligi" uchun bu yerda
            # HECH QAYERGA yuborilmaydi (yuqoridagi izohga qarang).
            continue

        lines = []
        if paused:
            lines.append(f"\U0001F6D1 CPL chegarasi oshgani uchun {len(paused)} ta reklama AVTOMATIK pauza qilindi (LLM'siz, darhol):\n")
            for p in paused:
                lines.append(f"- {p['name']} ({p['ad_id']}): {p['reason']}")
        if warned:
            lines.append(f"\n⚠️ {len(warned)} ta reklamada CPL chegaradan oshdi (ogohlantirish -- reklama O'CHIRILMADI, "
                         "qaror sizda; avtomatik pauzani Sozlamalar -> CPL bo'limida yoqish mumkin):\n")
            for w in warned:
                lines.append(f"- {w['name']} ({w['ad_id']}): {w['reason']}")
        if errors:
            lines.append("\n⚠️ Pauza qilishga urinishda xatoliklar:")
            for e in errors:
                lines.append(f"- {e}")
        message = "\n".join(lines)
        _tg_send(chat_id, message)
    return overall


def job_lead_sync() -> dict:
    """Har 15 daqiqada. 2026-09, multi-tenant (foydalanuvchi so'rovi: "yangi
    kompaniya ochilganda o'z reklama hisobidan lidlari o'z CRM'iga tushishi
    kerak"): endi `meta_page_id`/`meta_access_token` ulagan HAR BIR kompaniya
    bo'yicha aylanadi (`lead_sync.sync_all_companies()`) -- eski yagona
    (global) akkaunt `sync_once()` o'rniga. Har bir kompaniyaning yangi
    lidlari to'g'ridan-to'g'ri O'SHA kompaniyaning `company_id`si bilan
    yoziladi, shuning uchun bu yerda alohida Telegram fan-out shart emas
    (`job_ig_dm_sync`dan farqli o'laroq -- lead sync o'zi xabar yubormaydi,
    faqat bazaga yozadi)."""
    try:
        overall = lead_sync.sync_all_companies()
    except Exception as e:
        logger.exception("Lead sync xatosi")
        return {"error": str(e)}
    try:
        _lead_sync_alerts(overall)
    except Exception:
        logger.exception("Lead sync ogohlantirishini yuborishda xato")
    return overall


# 2026-10, foydalanuvchi so'rovi ("web crm ga leadlani avtomatik aniq
# tortvotimi bir uzilib qovoti"): sync ketma-ket xato bersa (token tugagan,
# ruxsat olib qo'yilgan, sahifa uzilgan) bu ILGARI faqat Analitika sahifasida
# ko'rinardi -- endi kompaniyaning Telegram guruhiga xabar boradi (6 soatda
# ko'pi bilan bir marta) va tiklanganda "tiklandi" xabari.
LEAD_SYNC_ALERT_AFTER_FAILURES = 6          # 6 x 5 daqiqa = 30 daqiqa uzilish
LEAD_SYNC_ALERT_REPEAT_SECONDS = 6 * 3600


def _company_group_chat(company_id) -> "int | None":
    session = db.get_session()
    try:
        with db.unscoped():
            company = session.query(db.Company).get(company_id)
        raw = getattr(company, "telegram_group_id", None) if company else None
    finally:
        session.close()
    try:
        return int(raw) if raw else None
    except (TypeError, ValueError):
        return None


def _lead_sync_alerts(overall: dict) -> None:
    import time as _time
    for company_id, result in (overall.get("per_company") or {}).items():
        if result.get("skipped"):
            continue
        status = lead_sync.get_last_status(company_id) or {}
        alert_key = f"lead_sync_alert_at:{company_id}"
        last_alert = kv_store.get_json(alert_key, default=None)
        failures = int(status.get("consecutive_failures") or 0)
        if failures >= LEAD_SYNC_ALERT_AFTER_FAILURES:
            if last_alert and _time.time() - float(last_alert) < LEAD_SYNC_ALERT_REPEAT_SECONDS:
                continue
            chat_id = _company_group_chat(company_id)
            if chat_id is None:
                continue
            errs = (result.get("errors") or status.get("errors") or ["noma'lum xato"])[:2]
            last_ok = (status.get("last_success_at") or "")[:16].replace("T", " ")
            text = (
                "⚠️ Lidlar CRM'ga tushmayapti — Meta'dan lid tortish "
                f"{failures * 15} daqiqadan beri xato bermoqda.\n"
                + "".join(f"\n• {e}" for e in errs)
                + (f"\n\nOxirgi muvaffaqiyatli tekshiruv: {last_ok} (UTC)." if last_ok else "")
                + "\n\nYechim: Sozlamalar → Hisoblarni ulash → Facebook'ni qayta ulang. "
                "Tiklangach, shu vaqt oralig'idagi lidlar avtomatik tortib olinadi."
            )
            if _tg_send(chat_id, text).get("ok"):
                kv_store.set_json(alert_key, _time.time())
        elif failures == 0 and last_alert:
            chat_id = _company_group_chat(company_id)
            if chat_id is not None:
                _tg_send(chat_id, "✅ Lid sinxronizatsiyasi tiklandi — uzilish vaqtidagi lidlar CRM'ga tortib olindi.")
            kv_store.set_json(alert_key, None)


def job_deliver_webhooks() -> dict:
    """2026-09, "Marketplace" (foydalanuvchi so'rovi -- "hamma crmlarni
    ulash mumkin bolsin"): chiquvchi CRM webhook sozlagan HAR BIR
    kompaniya uchun, hali yuborilmagan yangi lead'larni tashqi CRM'ga
    yuboradi (`integrations.dispatch_pending_webhooks`). AI/OpenAI
    xarajati yo'q -- shuning uchun tez-tez (har 5 daqiqada) ishga
    tushirish xavfsiz."""
    session = db.get_session()
    try:
        return integrations.dispatch_pending_webhooks(session)
    except Exception as e:
        logger.exception("CRM webhook yetkazishda xatolik")
        return {"error": str(e)}
    finally:
        session.close()


def job_call_sync() -> dict:
    """Mening qo'ng'iroqlarim (Moi Zvonki) integratsiyasi -- na platforma
    egasi (global ENV), na hech qanday kompaniya o'z hisobini ulamagan
    bo'lsa, hech narsa qilmasdan tinch qaytadi (xato/log emas, chunki bu
    ixtiyoriy integratsiya). Har safar yangi qo'ng'iroqlarni tortib
    olgandan keyin `reconcile_existing_records()` ham chaqiriladi -- shu
    bilan menejer telefon raqami keyinroq o'zgartirilsa/to'ldirilsa ham,
    bazadagi ESKI yozuvlar avtomatik to'g'irlanadi/tozalanadi (qo'lda
    "call-cleanup" bosish shart emas).

    2026-09, Item J auditi (🔴 KRITIK, 7-band -- "Moy Zvonki call-sync
    hardcoded to one company"): ILGARI bu FAQAT platforma egasining global
    ENV hisobini (`sync_once()`) sinxronlardi -- endi
    `call_sync.sync_all_companies()` orqali HAR BIR (o'z Moi Zvonki
    hisobini ulagan) kompaniya UCHUN ALOHIDA sinxronlanadi (`job_watch_cycle`/
    `lead_sync.sync_all_companies` bilan bir xil naqsh). `reconcile_existing_records()`
    ham o'zi multi-tenant (har bir yozuv FAQAT o'z kompaniyasi menejerlariga
    solishtiriladi) -- shuning uchun bitta umumiy chaqiruv YETARLI.

    2026-09, foydalanuvchi ANIQ so'rovi ("audio tahlil qilishni o'chirib
    tashla to'liq va audiolar kelishi lekin bo'laversin"): bu job faqat
    qo'ng'iroq yozuvlarini (audio bilan) tortib olib, Audio sahifasida
    ko'rinadigan qiladi -- AI tahlil/transkripsiya BUTUNLAY OLIB TASHLANDI
    (avval ham xarajat sababli o'chiq qoldirilgan edi, endi kod darajasida
    ham yo'q -- `call_analysis.py`dagi tegishli qism va shu yerdagi
    `job_call_analysis()` o'chirildi)."""
    try:
        result = call_sync.sync_all_companies()
        try:
            result["reconcile"] = call_sync.reconcile_existing_records()
        except Exception:
            logger.exception("Qo'ng'iroq yozuvlarini tozalashda xatolik")
        return result
    except Exception as e:
        logger.exception("Qo'ng'iroq sync xatosi")
        return {"error": str(e)}


def job_lead_cleanup() -> dict:
    """FOYDALANUVCHI ANIQ SO'ROVI bilan (2026-08) qo'lda ishga tushiriladigan
    BIR MARTALIK tozalash -- (#190) tuzatilgandan keyingi birinchi (buzilgan)
    lead-sync butun tarixiy Meta lead arxivini "yangi" deb bazaga yozib
    yuborgan edi. Bu job o'sha eski backlog'ni o'chiradi (haqiqiy sotuvi
    bo'lgan lead'larga tegmaydi) -- `/api/trigger/lead-cleanup`."""
    try:
        return lead_sync.cleanup_backlog_leads()
    except Exception as e:
        logger.exception("Lead backlog tozalashda xatolik")
        return {"error": str(e)}


def job_call_debug() -> dict:
    """VAQTINCHALIK (2026-08): barcha qo'ng'iroq "skipped_unmatched" bo'lib
    chiqqanda -- xom Moi Zvonki javobini va menejerlar telefon raqamlarini
    yonma-yon ko'rish uchun (`/api/trigger/call-debug`)."""
    try:
        return call_sync.debug_sample_calls()
    except Exception as e:
        logger.exception("Call-debug xatosi")
        return {"error": str(e)}


def job_call_cleanup() -> dict:
    """Mavjud `CallRecord`larni DARHOL qayta tekshiradi/tozalaydi --
    foydalanuvchi Menejerlar sahifasida telefon raqamini to'g'irlagandan
    keyin 20 daqiqa (keyingi avtomatik call-sync) kutmasdan darhol natija
    ko'rish uchun (`/api/trigger/call-cleanup`)."""
    try:
        return call_sync.reconcile_existing_records()
    except Exception as e:
        logger.exception("Qo'ng'iroq yozuvlarini tozalashda xatolik")
        return {"error": str(e)}


def job_smm_sync() -> dict:
    """Instagram Business + Facebook Page uchun organik SMM statistikasini
    (obunachilar, postlar, qamrov) tortib oladi -- "SMM hisobot" sahifasi
    (`/smm`) shu ma'lumotdan foydalanadi. 2026-09, multi-tenant: endi
    `meta_page_id`/`meta_access_token` ulagan HAR BIR kompaniya bo'yicha
    aylanadi (`sync_all_companies()`) -- eski yagona-akkaunt `sync_once()`
    o'rniga, shunda "bitta tugma bilan ulash" orqali qo'shilgan boshqa
    kompaniyalarning ham /smm sahifasi haqiqiy ma'lumot bilan to'ladi.
    Hech kim ulamagan bo'lsa jim qaytadi (xato emas, ixtiyoriy integratsiya)."""
    try:
        return smm_sync.sync_all_companies()
    except Exception as e:
        logger.exception("SMM sync xatosi")
        return {"error": str(e)}


def job_ig_dm_sync() -> dict:
    """Har 15 daqiqada -- Instagram DM suhbatlarini Meta'dan tortib
    yangilaydi (2026-08, foydalanuvchi so'rovi: "ig chatlarni tahlilini
    ham qoshish kerak"). Bu job AI ISHLATMAYDI (bepul) -- faqat
    yangi xabarlarni yozadi va uzoq vaqt javobsiz qolgan suhbatlarni
    aniqlaydi (`orchestrator.enforce_cpl_hard_kill`/`job_cpl_hard_kill`
    bilan bir xil naqsh: biznes-mantiq `ig_dm_sync.py`da, Telegram
    yuborish shu yerda).

    2026-09, multi-tenant (foydalanuvchi so'rovi: "boshqa kompaniyalar
    ham Instagram ulasin, ularniki HAM ishlasin"): endi
    `meta_page_id`/`meta_access_token` ulagan HAR BIR kompaniya bo'yicha
    aylanadi (`sync_all_companies()`). MUHIM: har bir kompaniyaning
    javobsiz-suhbat ogohlantirishi FAQAT o'sha kompaniyaning O'Z
    `Company.telegram_group_id`siga yuboriladi -- platforma egasining
    umumiy `_full_activity_targets()` guruhiga EMAS, chunki boshqa
    kompaniyaning mijozi bilan yozishmasi (ism, xabar matni) begona
    Telegram guruhiga chiqib ketishi mumkin emas. Kompaniya o'z guruhini
    hali sozlamagan bo'lsa ogohlantirish shunchaki YUBORILMAYDI (boshqa
    hech kimning guruhiga ham tushmaydi) -- bu ataylab shunday, boshqa
    kompaniyaning ma'lumoti sizib chiqishidan ko'ra "ogohlantirish
    yo'qolib qolishi" xavfsizroq.
    META_ACCESS_TOKEN/META_PAGE_ID sozlanmagan yoki Instagram Business
    akkaunt ulanmagan kompaniyalar uchun jim o'tkazib yuboriladi (xato
    emas, ixtiyoriy integratsiya)."""
    try:
        overall = ig_dm_sync.sync_all_companies()
    except Exception as e:
        logger.exception("Instagram DM sync xatosi")
        return {"error": str(e)}

    for company_id, result in (overall.get("per_company") or {}).items():
        overdue = result.get("overdue") or []
        if not overdue:
            continue

        chat_id = None
        session = db.get_session()
        try:
            with db.unscoped():
                company = session.query(db.Company).get(company_id)
            raw_group_id = getattr(company, "telegram_group_id", None) if company else None
        finally:
            session.close()
        if raw_group_id:
            try:
                chat_id = int(raw_group_id)
            except (TypeError, ValueError):
                logger.warning("Company id=%s telegram_group_id noto'g'ri formatda: %r", company_id, raw_group_id)
        if chat_id is None:
            # Kompaniya o'z Telegram guruhini hali sozlamagan -- boshqa
            # kompaniyaning guruhiga "sizib chiqmasligi" uchun bu yerda
            # HECH QAYERGA yuborilmaydi (yuqoridagi izohga qarang).
            continue

        lines = [f"\U0001F4E9 {len(overdue)} ta Instagram DM {ig_dm_sync.UNANSWERED_ALERT_MINUTES}+ daqiqadan beri javobsiz:\n"]
        for o in overdue:
            lines.append(f"- {o['customer']}: \"{o['preview']}\" ({o['since_minutes']} daqiqadan beri)")
        message = "\n".join(lines)
        tg_result = _tg_send(chat_id, message)
        if tg_result.get("ok"):
            for o in overdue:
                ig_dm_sync.mark_alert_sent(o["conversation_id"])
    return overall


def job_ig_dm_analysis() -> dict:
    """Har 3 soatda -- Instagram DM suhbatlariga gpt-4o-mini bilan
    lid-sifat bahosi beradi (2026-08, foydalanuvchi so'rovi, xarajatni
    nazorat qilish uchun ATAYLAB davriy, real-vaqtda EMAS -- `ig_dm_analysis.py`
    modul izohiga qarang). FAQAT oxirgi tahlildan beri yangi xabar kelgan
    suhbatlar tahlil qilinadi -- o'zgarmagan suhbat qayta ishlanmaydi."""
    try:
        return ig_dm_analysis.analyze_pending_conversations()
    except Exception as e:
        logger.exception("Instagram DM tahlilida xatosi")
        return {"error": str(e)}


def job_competitor_analysis() -> dict:
    """Har kuni soat 10:00 -- har bir kompaniya uchun NAVBATI KELGAN
    (2 kun yoki undan ko'p tahlil qilinmagan) BITTA faol raqobatchini
    Meta Ad Library orqali yangilaydi va ALOHIDA qisqa amaliy hisobot
    tayyorlab yuboradi (2026-09, foydalanuvchi so'rovi: "har 2 kunda bir
    raqobatchilani analiz qilsin va tahlilni bot orqali yuborsin" --
    ILGARI BARCHA raqobatchilar kuniga BITTA umumiy xabarga birlashtirilar
    edi, `competitor_analytics.analyze_due_competitor()`ga qarang).
    Raqobatchi qo'shilmagan -- yoki bor-u, birortasining ham navbati
    kelmagan -- bo'lsa jim qaytadi.

    2026-09, multi-tenant xavfsizlik tuzatishi (foydalanuvchi so'rovi:
    "endi bir necha kompaniya bor, malumotla adashib ketmasin ... tg bot
    hisobotlar"): ILGARI `competitor_sync.sync_once()`/
    `competitor_analytics.build_daily_report()` HECH QANDAY kompaniya
    scope'isiz chaqirilardi -- `Competitor`/`CompetitorAd` modellari
    `_COMPANY_SCOPED_MODELS` ro'yxatida bor-u, lekin bu vazifa scope'ni
    hech qachon FAOLLASHTIRMAGANI uchun avtomatik filtr ishlamas edi
    (`db.py`: `_current_company_id is None` bo'lsa filtrsiz). Natijada
    BARCHA kompaniyalarning raqobatchilari BITTA hisobotga aralashib,
    FAQAT platforma egasining `_full_activity_targets()` guruhiga
    yuborilardi -- boshqa kompaniyalar esa o'zining raqobatchi hisobotini
    UMUMAN OLMAS edi. Endi har bir faol kompaniya `db.scoped_as(company_id)`
    bilan ALOHIDA sinxronlanadi va o'zining hisobotini oladi -- platforma
    egasi eski (`_full_activity_targets()`) guruhiga, boshqa har bir
    kompaniya FAQAT o'zining `Company.telegram_group_id`siga (sozlanmagan
    bo'lsa -- hech qayerga, xato emas)."""
    default_company_id = db.get_default_company_id()

    session = db.get_session()
    try:
        with db.unscoped():
            companies = session.query(db.Company).filter(db.company_paid_up_clause()).all()
            company_rows = [{"id": c.id, "telegram_group_id": c.telegram_group_id} for c in companies]
    finally:
        session.close()

    results = {}
    for c in company_rows:
        company_id = c["id"]
        is_owner = company_id == default_company_id
        if is_owner:
            targets = _full_activity_targets()
        elif c["telegram_group_id"]:
            targets = [int(c["telegram_group_id"])]
        else:
            targets = []
        if not targets:
            results[company_id] = "guruh sozlanmagan -- o'tkazib yuborildi"
            continue
        try:
            with db.scoped_as(company_id):
                analysis = competitor_analytics.analyze_due_competitor()
        except Exception as e:
            logger.exception("Raqobatchilar tahlilida xatolik (kompaniya #%s)", company_id)
            safe_msg = meta_api.safe_error_message(e)
            for cid in targets:
                _tg_send(cid, f"⚠️ Raqobatchilar tahlilida xatolik: {safe_msg}")
            results[company_id] = f"xato: {safe_msg}"
            continue
        if not analysis:
            results[company_id] = "raqobatchi yo'q yoki hali navbati kelmagan"
            continue
        for cid in targets:
            _tg_send(cid, analysis["telegram_text"])
        results[company_id] = f"yuborildi ({analysis['competitor_name']}) -> {targets}"
    return results


def job_followup_reminders() -> dict:
    """"Qayta aloqa" (follow-up) eslatmasi -- ish kuni davomida BIR NECHA
    MARTA (har safar bu job cron orqali chaqirilganda, pastga qarang),
    `Lead.next_contact_at` BUGUN yoki undan OLDINROQ (kechiktirilgan)
    bo'lgan har bir lead uchun:
      - shu leadga biriktirilgan menejerga (agar `Manager.telegram_user_id`
        to'ldirilgan bo'lsa) SHAXSIY Telegram xabar -- "bugun kimlar bilan
        qayta bog'lanish kerak" ro'yxati (eng ko'p kechikkani birinchi).
      - kompaniyaning "vazifalar guruhi"ga (`Company.tasks_group_id`,
        bo'lmasa `telegram_group_id`ga -- `resolved_tasks_group_id()`)
        UMUMIY qisqa xulosa -- nechta lead kechikkan/bugungi, va
        biriktirilmagan (egasiz) qayta aloqalar bo'lsa alohida
        ogohlantirish (ular hech kimga yuborilmaydi, chunki egasi yo'q --
        admin o'zi ko'rib biriktirishi kerak).
    CRM'dagi "/qayta-aloqa" sahifasi bilan BIR XIL mantiq (`app.py:
    followups_list`).

    2026-09, foydalanuvchi so'rovi ("qayta aloqaga... majburiy eslatish
    kerak... menejer javob bermaguncha bir necha marta qayta eslatib
    tursin"): ILGARI bu job kuniga FAQAT BIR MARTA (08:30) ishga tushardi.
    Endi (`_register_jobs()`ga qarang) ish soatlari davomida bir necha
    marta chaqiriladi -- job'ning o'zida qo'shimcha "cooldown" mantig'i
    YO'Q (har safar chaqirilganda hali hal qilinmagan (next_contact_at
    o'zgarmagan) har bir lead uchun QAYTA eslatadi -- bu ATAYLAB, chunki
    "hal qilinmaguncha eslatib turish" aynan so'ralgan xatti-harakat).
    `Lead.followup_reminder_count`/`followup_last_reminded_at` faqat
    HISOB YURITISH uchun (necha marta eslatilgani -- admin eskalatsiyasida
    ko'rsatiladi), spam-to'xtatish uchun EMAS.

    2026-09, multi-tenant xavfsizlik tuzatishi (foydalanuvchi so'rovi:
    "endi bir necha kompaniya bor, leadlar adashib chalkashmasin"): ILGARI
    `session.query(db.Lead)` HECH QANDAY kompaniya filtrisiz edi -- fon
    vazifalarida (`app.py`dagi HTTP `before_request`dan farqli o'laroq)
    avtomatik tenant-filtr FAOL EMAS (`db.py`dagi `_apply_tenant_scope`:
    `_current_company_id is None` bo'lsa filtrsiz o'tkazib yuboradi). Bu
    HAMMA kompaniyaning bugungi/kechikkan qayta-aloqa leadlarini BITTA
    ro'yxatga QO'SHIB, umumiy xulosani (masalan "5 ta kechikkan") FAQAT
    platforma egasining `_full_activity_targets()` guruhiga yuborardi --
    boshqa kompaniyalarning mijoz ismi/telefoni ham o'sha begona guruhga
    sizib chiqishi mumkin edi. Endi HAR BIR faol kompaniya bo'yicha
    ALOHIDA, `db.scoped_as(company_id)` bilan ANIQ tenant-filtrlangan
    holda ishlaydi -- umumiy xulosa platforma egasi uchun eski
    (`_full_activity_targets()`) guruhga, boshqa har bir kompaniya uchun
    FAQAT o'zining vazifalar guruhiga (sozlanmagan bo'lsa -- hech qayerga,
    xato emas)."""
    now = dt.datetime.utcnow()
    today_end = now.replace(hour=23, minute=59, second=59, microsecond=0)
    default_company_id = db.get_default_company_id()

    session = db.get_session()
    try:
        with db.unscoped():
            companies = session.query(db.Company).filter(db.company_paid_up_clause()).all()
            company_rows = [{"id": c.id, "tasks_group_id": c.resolved_tasks_group_id()} for c in companies]
    finally:
        session.close()

    def _line(lead) -> str:
        days_late = (now.date() - lead.next_contact_at.date()).days
        when = "BUGUN" if days_late == 0 else f"{days_late} kun KECHIKDI"
        name = lead.full_name or "Noma'lum"
        phone = lead.phone or "-"
        note = f" -- {lead.next_contact_note}" if lead.next_contact_note else ""
        return f"  • {name} ({phone}) [{when}]{note}"

    total_due = total_overdue = total_sent_to_managers = total_unassigned = 0
    errors = []

    for crow in company_rows:
        company_id = crow["id"]
        session = db.get_session()
        try:
            with db.scoped_as(company_id):
                due = (
                    session.query(db.Lead)
                    .filter(db.Lead.next_contact_at.isnot(None), db.Lead.next_contact_at <= today_end)
                    .order_by(db.Lead.next_contact_at.asc())
                    .all()
                )
                if not due:
                    continue

                by_manager: dict[int, list] = {}
                unassigned = []
                for lead in due:
                    if lead.assigned_manager_id:
                        by_manager.setdefault(lead.assigned_manager_id, []).append(lead)
                    else:
                        unassigned.append(lead)

                sent_to_managers = 0
                if by_manager:
                    managers = session.query(db.Manager).filter(db.Manager.id.in_(by_manager.keys()), db.Manager.is_active.is_(True)).all()
                    for m in managers:
                        if not m.telegram_user_id:
                            continue
                        leads = by_manager.get(m.id, [])
                        if not leads:
                            continue
                        text = f"\U0001F4DE Bugungi qayta aloqalar ({len(leads)} ta):\n\n" + "\n".join(_line(l) for l in leads)
                        result = _tg_send(int(m.telegram_user_id), text)
                        if result["ok"]:
                            sent_to_managers += 1
                            # 2026-09: har safar haqiqatan eslatilganda
                            # hisoblagich oshadi -- admin eskalatsiyasida
                            # "bu lead N marta eslatildi" ko'rsatish uchun.
                            for lead in leads:
                                lead.followup_reminder_count = (lead.followup_reminder_count or 0) + 1
                                lead.followup_last_reminded_at = now
                        else:
                            logger.warning("Qayta aloqa eslatmasi menejer %s (telegram_user_id=%s)ga yuborilmadi: %s", m.username, m.telegram_user_id, result["error"])
                    session.commit()

                if company_id == default_company_id:
                    targets = _full_activity_targets()
                else:
                    targets = []
                    if crow["tasks_group_id"]:
                        try:
                            targets = [int(crow["tasks_group_id"])]
                        except (TypeError, ValueError):
                            logger.warning("Company id=%s vazifalar guruhi ID noto'g'ri formatda: %r", company_id, crow["tasks_group_id"])

                if targets:
                    overdue_count = sum(1 for l in due if l.next_contact_at.date() < now.date())
                    today_count = len(due) - overdue_count
                    summary = (
                        f"\U0001F514 Qayta aloqa xulosasi: bugun {today_count} ta, kechikkan {overdue_count} ta "
                        f"(jami {len(due)} ta)."
                    )
                    if unassigned:
                        summary += f"\n⚠️ {len(unassigned)} ta lead HECH KIMGA biriktirilmagan -- egasiz qoldi:\n" + "\n".join(_line(l) for l in unassigned[:10])
                    for cid in targets:
                        _tg_send(cid, summary)

                total_due += len(due)
                total_overdue += sum(1 for l in due if l.next_contact_at.date() < now.date())
                total_sent_to_managers += sent_to_managers
                total_unassigned += len(unassigned)
        except Exception as e:
            logger.exception("Qayta aloqa eslatmasida xatolik (company_id=%s)", company_id)
            errors.append(f"{company_id}: {e}")
        finally:
            session.close()

    result = {"due_count": total_due, "overdue_count": total_overdue, "sent_to_managers": total_sent_to_managers, "unassigned": total_unassigned}
    if errors:
        result["errors"] = errors
    return result


def job_followup_admin_escalation() -> dict:
    """2026-09, foydalanuvchi so'rovi ("agar menejer kunning oxirigacha ham
    javob bermasa, kompaniya egasiga alohida signal ketsin"): kechqurun
    BIR MARTA ishga tushadi (`_register_jobs()`ga qarang) -- kamida bir
    marta eslatilgan (`Lead.followup_reminder_count > 0`), lekin hali ham
    "hal qilinmagan" (`next_contact_at` shu kunga/undan oldinga tegishli
    bo'lib qolgan -- menejer harakat qilganda bu maydon o'zgaradi/nolga
    tushadi, qarang: `app.py: lead_detail()`) lidlarni menejer bo'yicha
    guruhlab, HAR BIR admin (`Manager.role == "admin"`, `telegram_user_id`
    to'ldirilgan)ga SHAXSIY xabar yuboradi."""
    now = dt.datetime.utcnow()
    today_end = now.replace(hour=23, minute=59, second=59, microsecond=0)

    session = db.get_session()
    try:
        with db.unscoped():
            company_ids = [c.id for c in session.query(db.Company).filter(db.company_paid_up_clause()).all()]
    finally:
        session.close()

    total_escalated = 0
    errors = []
    for company_id in company_ids:
        session = db.get_session()
        try:
            with db.scoped_as(company_id):
                overdue = (
                    session.query(db.Lead)
                    .filter(
                        db.Lead.next_contact_at.isnot(None),
                        db.Lead.next_contact_at <= today_end,
                        db.Lead.followup_reminder_count > 0,
                    )
                    .order_by(db.Lead.next_contact_at.asc())
                    .all()
                )
                if not overdue:
                    continue

                admins = (
                    session.query(db.Manager)
                    .filter(db.Manager.role == "admin", db.Manager.is_active.is_(True), db.Manager.telegram_user_id.isnot(None))
                    .all()
                )
                if not admins:
                    continue

                by_manager: dict[int, list] = {}
                for lead in overdue:
                    by_manager.setdefault(lead.assigned_manager_id or 0, []).append(lead)
                manager_ids = [k for k in by_manager if k]
                managers_lookup = {m.id: m for m in session.query(db.Manager).filter(db.Manager.id.in_(manager_ids)).all()} if manager_ids else {}

                lines = [f"\U0001F6A8 Kun oxirigacha hali hal qilinmagan qayta aloqalar ({len(overdue)} ta):"]
                for mgr_id, leads in by_manager.items():
                    mgr = managers_lookup.get(mgr_id)
                    mgr_name = (mgr.full_name or mgr.username) if mgr else "Biriktirilmagan"
                    lines.append(f"\n{mgr_name} -- {len(leads)} ta:")
                    for lead in leads[:10]:
                        name = lead.full_name or "Noma'lum"
                        phone = lead.phone or "-"
                        lines.append(f"  • {name} ({phone}) -- {lead.followup_reminder_count} marta eslatilgan, hali javobsiz")
                    if len(leads) > 10:
                        lines.append(f"  ... va yana {len(leads) - 10} ta")
                text = "\n".join(lines)

                for admin in admins:
                    _tg_send(int(admin.telegram_user_id), text)
                total_escalated += len(overdue)
        except Exception as e:
            logger.exception("Qayta aloqa eskalatsiyasida xatolik (company_id=%s)", company_id)
            errors.append(f"{company_id}: {e}")
        finally:
            session.close()

    result = {"escalated_leads": total_escalated}
    if errors:
        result["errors"] = errors
    return result


def _desired_state(now_hhmm: str, on_time: str, off_time: str) -> str:
    """`on_time` dan `off_time`gacha bo'lgan oraliqda "on", qolgan vaqtda "off"
    qaytaradi. `off_time < on_time` bo'lsa (masalan on=22:00, off=08:00 --
    kechasi yoqiq, kunduzi o'chiq) ham to'g'ri ishlaydi -- yarim tunni kesib
    o'tadigan oraliq alohida hisoblanadi."""
    if on_time == off_time:
        return "on"  # cheklovsiz holat -- doimo yoqiq deb hisoblanadi
    if on_time < off_time:
        return "on" if on_time <= now_hhmm < off_time else "off"
    return "on" if now_hhmm >= on_time or now_hhmm < off_time else "off"


def job_standing_tasks() -> str:
    """Foydalanuvchi Telegram orqali bir marta qo'ygan `schedule_on_off`
    vazifalarini (`db.StandingTask`) joriy Toshkent vaqtiga solishtirib,
    kerak bo'lsa Meta'da avtomatik yoqadi/o'chiradi -- foydalanuvchi qayta
    buyruq berishi shart emas. Faqat HOLAT O'ZGARGANDA (last_desired_state'dan
    farqli bo'lganda) Meta API'ga murojaat qiladi -- keraksiz qayta so'rovlar
    yubormaslik uchun."""
    now = tz_utils.now_local()  # Toshkent = UTC+5
    now_hhmm = now.strftime("%H:%M")
    session = db.get_session()
    changes_by_chat: dict = {}
    errors_by_chat: dict = {}
    try:
        # Barcha kompaniyalarning vazifalari -- ATAYLAB filtrsiz; har bir vazifa
        # FAQAT o'z `company_id`sining Meta tokeni bilan bajariladi (pastda).
        with db.unscoped():
            tasks = session.query(db.StandingTask).filter_by(is_active=True).all()
            # 2026-09, xavfsizlik/ishonchlilik tuzatishi ("bir ikkita xatolar
            # chiqyapti, o'chirmayapti vaqtida"): ILGARI bu yer HAR BIR vazifani
            # (qaysi kompaniyaga tegishli bo'lishidan qat'iy nazar) doim GLOBAL
            # (ENV) token bilan bajarardi -- ya'ni boshqa kompaniyaning
            # `schedule_on_off` vazifasi ATAYLAB ulangan O'Z Meta hisobi emas,
            # PLATFORMA EGASINING hisobiga (yoki, ehtimolroq, mavjud bo'lmagan
            # `object_id`ga -- shu sabab "xato chiqib, o'chirmayapti" belgisi)
            # yuborilardi. Endi har bir vazifaning O'Z kompaniyasining Meta
            # token'i bilan bajariladi (bitta so'rovda oldindan xaritaga
            # yig'ilgan -- har bir vazifa uchun alohida DB so'rov shart emas).
            company_ids = {t.company_id for t in tasks if t.company_id is not None}
            creds_by_company: dict = {}
            if company_ids:
                with db.unscoped():
                    for c in session.query(db.Company).filter(db.Company.id.in_(company_ids)).all():
                        creds_by_company[c.id] = c.get_meta_access_token()

            for t in tasks:
                desired = _desired_state(now_hhmm, t.on_time, t.off_time)
                if desired == t.last_desired_state:
                    continue
                access_token = creds_by_company.get(t.company_id)
                # 2026-10-01 (audit): token bo'lmasa `access_token=None` ENV
                # (platforma EGASINING) tokeniga tushib qolardi. ENV faqat
                # egasining (standart) kompaniyasi uchun; boshqasida -- xato.
                if not access_token and t.company_id != db.get_default_company_id():
                    t.last_error = "Kompaniyaning Meta hisobi ulanmagan -- vazifa bajarilmadi."
                    errors_by_chat.setdefault(t.chat_id, []).append((t.object_name or t.object_id, t.last_error))
                    continue
                try:
                    (meta_api.activate_object if desired == "on" else meta_api.pause_object)(t.object_id, access_token=access_token)
                    t.last_desired_state = desired
                    t.last_checked_at = now
                    t.last_error = None
                    changes_by_chat.setdefault(t.chat_id, []).append((t.object_name or t.object_id, desired))
                except Exception as e:
                    safe_msg = meta_api.safe_error_message(e)
                    t.last_error = safe_msg
                    logger.exception("Standing task xatosi (object_id=%s, company_id=%s)", t.object_id, t.company_id)
                    errors_by_chat.setdefault(t.chat_id, []).append((t.object_name or t.object_id, safe_msg))
            session.commit()
    finally:
        session.close()

    for chat_id, changes in changes_by_chat.items():
        lines = ["\U0001F550 Avtomatik jadval bo'yicha o'zgarish:"]
        for name, desired in changes:
            verb = "yoqdim" if desired == "on" else "o'chirdim"
            lines.append(f"   🔧 {name}: {verb}")
        try:
            _tg_send(int(chat_id), "\n".join(lines))
        except (TypeError, ValueError):
            pass
    for chat_id, errs in errors_by_chat.items():
        lines = ["⚠️ Avtomatik jadvalda xatolik chiqdi:"]
        for name, err in errs:
            lines.append(f"   {name}: {err}")
        try:
            _tg_send(int(chat_id), "\n".join(lines))
        except (TypeError, ValueError):
            pass

    total_changed = sum(len(v) for v in changes_by_chat.values())
    total_errors = sum(len(v) for v in errors_by_chat.values())
    if not total_changed and not total_errors:
        return "o'zgarish yo'q"
    return f"o'zgardi={total_changed}, xato={total_errors}"


def _chat_still_authorized(session, chat_id, company_id) -> bool:
    """Chat hali ham shu kompaniyaga tegishlimi va kompaniya obunasi faolmi:
    kompaniya guruhi / vazifalar guruhi, FAOL xodimning shaxsiy chati yoki
    (egasi kompaniyasi uchun) ENV'dagi egasi guruhlari."""
    if company_id is None or chat_id is None:
        return False
    chat = str(chat_id)
    with db.unscoped():
        company = session.get(db.Company, company_id)
        if company is None or not company.is_paid_up():
            return False
        if chat in (company.telegram_group_id, company.tasks_group_id):
            return True
        if company_id == db.get_default_company_id():
            for env_name in ("TELEGRAM_AGENTS_GROUP_ID", "TELEGRAM_REPORT_GROUP_ID"):
                if os.environ.get(env_name, "").strip() == chat:
                    return True
        return session.query(db.Manager.id).filter(
            db.Manager.telegram_user_id == chat, db.Manager.company_id == company_id,
            db.Manager.is_active.is_(True),
        ).first() is not None


def job_standing_reports() -> str:
    """Foydalanuvchi Telegram orqali qo'shgan QO'SHIMCHA doimiy hisobot
    vaqtlarini (`db.StandingReport`) tekshiradi -- vaqti kelgan va bugun hali
    yuborilmagan hisobotlarni tayyorlab yuboradi. Asosiy 09:00 dagi kunlik
    hisobotni ALMASHTIRMAYDI, unga QO'SHIMCHA.

    2026-09, multi-tenant tuzatish (foydalanuvchi so'rovi: "leadlar/
    hisobotlar adashib chalkashmasin"): ILGARI bu yerda BITTA (platforma
    egasining, global ENV) hisobot quriladi va BARCHA due chat_id'larga
    (qaysi kompaniyaniki bo'lishidan qat'iy nazar) AYNAN O'SHA hisobot
    yuborilardi -- ya'ni boshqa kompaniya o'ziga "qo'shimcha hisobot vaqti"
    sozlasa ham, u platforma egasining ma'lumotini ko'rardi. Endi har bir
    chat qaysi kompaniyaga tegishli ekani (`Company.telegram_group_id`)
    aniqlanadi va O'SHA kompaniyaning O'Z hisobi bilan hisoblangan hisobot
    yuboriladi (bir nechta chat bir xil kompaniyaga tegishli bo'lsa, hisobot
    bir marta hisoblanadi -- keraksiz qayta so'rovlar yubormaslik uchun)."""
    now = tz_utils.now_local()
    now_hhmm = now.strftime("%H:%M")
    today_str = now.strftime("%Y-%m-%d")
    session = db.get_session()
    try:
        with db.unscoped():  # barcha kompaniyalarning hisobot vaqtlari
            reports = session.query(db.StandingReport).filter_by(is_active=True).all()
            # MUHIM: aniq tenglik emas ( >= ) -- job har 5 daqiqada ishlaydi, aniq
            # HH:MM daqiqasiga to'g'ri kelib qolmasligi mumkin. `last_sent_date`
            # bir kunda faqat BIR MARTA yuborilishini kafolatlaydi.
            due = [r for r in reports if now_hhmm >= r.time_hhmm and r.last_sent_date != today_str]
            for r in due:
                r.last_sent_date = today_str
            session.commit()
            # 2026-10-01: kompaniya chat'dan "taxmin" qilinmaydi (ilgari noma'lum
            # chat egasi kompaniyasiga tushardi) -- yozuvning O'Z company_id'si,
            # va chat hali ham shu kompaniyaga tegishli bo'lsagina yuboriladi.
            due_pairs = [
                (r.chat_id, r.company_id or db.get_default_company_id()) for r in due
                if _chat_still_authorized(session, r.chat_id, r.company_id or db.get_default_company_id())
            ]
            due_chat_ids = [c for c, _ in due_pairs]
    finally:
        session.close()

    if not due_chat_ids:
        return "hozircha hisobot vaqti yo'q"

    default_company_id = db.get_default_company_id()
    report_cache: dict = {}
    sent = []
    for chat_id, company_id in due_pairs:
        if company_id not in report_cache:
            fake_company = None
            if company_id is not None and company_id != default_company_id:
                cs = db.get_session()
                try:
                    with db.unscoped():
                        c = cs.query(db.Company).get(company_id)
                    if c is not None:
                        fake_company = _AdminReportCompanyCreds(
                            id=c.id, name=c.name,
                            meta_access_token=c.get_meta_access_token(), meta_ad_account_id=c.meta_ad_account_id,
                        )
                finally:
                    cs.close()
            try:
                report_cache[company_id] = orchestrator.build_admin_report(
                    now.strftime("%d.%m.%Y"), now.strftime("%H:%M"),
                    "Qo'shimcha (foydalanuvchi so'ragan) hisobot",
                    insight_kwargs={"date_preset": "today"},
                    company=fake_company,
                )
            except Exception as e:
                logger.exception("Qo'shimcha (standing) hisobot xatosi (company_id=%s)", company_id)
                report_cache[company_id] = f"⚠️ Qo'shimcha hisobotni tayyorlashda xatolik: {meta_api.safe_error_message(e)}"

        try:
            _tg_send(int(chat_id), report_cache[company_id])
            sent.append(chat_id)
        except (TypeError, ValueError):
            pass
    return f"yuborildi -> {sent}"


JOBS = {
    "admin-report": job_admin_report,
    "payme-autopay": job_payme_autopay,
    "trial-expiry-warning": job_trial_expiry_warning,
    "watch": job_watch_cycle,
    "budget": job_budget_check,
    "lead-sync": job_lead_sync,
    "lead-quality-report": job_lead_quality_report,
    "crm-webhook-out": job_deliver_webhooks,
    "lead-cleanup": job_lead_cleanup,
    "standing-tasks": job_standing_tasks,
    "standing-reports": job_standing_reports,
    "call-sync": job_call_sync,
    "call-cleanup": job_call_cleanup,
    "call-debug": job_call_debug,
    "followup-reminders": job_followup_reminders,
    "followup-admin-escalation": job_followup_admin_escalation,
    "smm-sync": job_smm_sync,
    "ig-dm-sync": job_ig_dm_sync,
    "ig-dm-analysis": job_ig_dm_analysis,
    "competitor-analysis": job_competitor_analysis,
}

_scheduler_started = False


def start_scheduler(app) -> None:
    """Flask ilova ishga tushganda BIR MARTA chaqiriladi. Gunicorn bir nechta
    worker bilan ishlayotgan bo'lsa, har bir worker o'zining schedulerini
    boshlab yuborishi mumkin (bir xil job bir necha marta ishga tushishi
    mumkin) -- shu sabab Render deploy'ida gunicorn `--workers 1` bilan
    ishga tushirilishi TAVSIYA ETILADI (README'da ko'rsatilgan), bot/scheduler
    holati bitta jarayonda qolishi uchun."""
    global _scheduler_started
    if _scheduler_started:
        return
    _scheduler_started = True

    scheduler = BackgroundScheduler(
        timezone=TIMEZONE,
        executors={"default": APSchedulerThreadPoolExecutor(max_workers=_SCHEDULER_MAX_CONCURRENT_JOBS)},
    )
    # MUHIM: har bir CronTrigger'ga ALOHIDA ham `timezone=TIMEZONE` beriladi
    # (2026-08, foydalanuvchi so'rovi: "har kuni 9da" xabari aslida 14:00da
    # kelib turgan holat kuzatilgan -- bu BackgroundScheduler darajasidagi
    # `timezone` sozlamasiga bog'liqligini kutish o'rniga, har bir trigger'ni
    # o'zi ham aniq Toshkent vaqtiga bog'lab, mumkin bo'lgan noaniqlikni
    # (masalan platforma darajasidagi TZ o'zgaruvchisi/muhit) yo'qotish uchun).
    scheduler.add_job(job_admin_report, CronTrigger(hour=9, minute=0, timezone=TIMEZONE), id="admin-report")
    scheduler.add_job(job_payme_autopay, CronTrigger(hour=7, minute=0, timezone=TIMEZONE), id="payme-autopay")  # 2026-09, kunlik hisobotdan OLDIN -- muddati tugagan/tugayotgan kompaniyalar avtomatik to'lansin
    scheduler.add_job(job_trial_expiry_warning, CronTrigger(hour=8, minute=0, timezone=TIMEZONE), id="trial-expiry-warning")  # 2026-09, payme-autopay'dan keyin, kunlik hisobotdan oldin
    # 2026-12, egasi qarori: Replix reklamani BOSHQARMAYDI (meta_api.ADS_MANAGEMENT_ENABLED
    # ga qarang) -- soatlik "AI audit + avtomatik tuzatish" va CPL avto-pauza
    # ishga tushirilmaydi. Lid tortish, hisobotlar va byudjet ogohlantirishi qoladi.
    if meta_api.ads_management_enabled():
        scheduler.add_job(job_watch_cycle, CronTrigger(minute=5, timezone=TIMEZONE), id="watch")  # har soatning 5-daqiqasida
        scheduler.add_job(job_cpl_hard_kill, CronTrigger(minute="*/15", timezone=TIMEZONE), id="cpl-hard-kill")  # LLM'siz, tez CPL xavfsizlik qatlami
    else:
        logger.info("Reklama boshqaruvi o'chirilgan: 'watch' va 'cpl-hard-kill' vazifalari ishga tushirilmadi")
    scheduler.add_job(job_budget_check, CronTrigger(hour="*/4", minute=10, timezone=TIMEZONE), id="budget")
    # 2026-10: real-vaqt `leadgen` webhook asosiy yo'l; polling zaxira -- 15 -> 5 daqiqa.
    scheduler.add_job(job_lead_sync, CronTrigger(minute="*/5", timezone=TIMEZONE), id="lead-sync")
    scheduler.add_job(job_lead_quality_report, CronTrigger(hour=LEAD_QUALITY_REPORT_HOUR, minute=0, timezone=TIMEZONE), id="lead-quality-report")
    scheduler.add_job(job_deliver_webhooks, CronTrigger(minute="*/5", timezone=TIMEZONE), id="crm-webhook-out")  # 2026-09, "Marketplace" -- AI xarajatisiz, tez-tez xavfsiz
    scheduler.add_job(job_standing_tasks, CronTrigger(minute="*/5", timezone=TIMEZONE), id="standing-tasks")
    scheduler.add_job(job_standing_reports, CronTrigger(minute="*/5", timezone=TIMEZONE), id="standing-reports")
    # 2026-09, foydalanuvchi ANIQ so'rovi ("audio tahlil qilishni o'chirib
    # tashla to'liq, audiolar kelishi lekin bo'laversin"): FAQAT qo'ng'iroq
    # sinxronizatsiyasi (audiolarning o'zi, Moi Zvonki'dan) ishlaydi -- AI
    # tahlil butunlay olib tashlandi (`job_call_analysis` va uning cron'i
    # ham endi kodda yo'q).
    scheduler.add_job(job_call_sync, CronTrigger(minute="*/20", timezone=TIMEZONE), id="call-sync")
    # 2026-09, foydalanuvchi so'rovi ("qayta aloqaga... majburiy eslatish
    # kerak... bir necha marta qayta eslatib tursin"): ILGARI kuniga
    # FAQAT BIR MARTA (08:30) edi -- endi ish soatlari davomida (09:00dan
    # 19:00gacha, har 2 soatda) bir necha marta qayta ishga tushadi.
    scheduler.add_job(job_followup_reminders, CronTrigger(hour="9-19/2", minute=0, timezone=TIMEZONE), id="followup-reminders")
    # Kun oxirida (ish kuni tugashiga yaqin) hali hal qilinmagan qayta
    # aloqalar bo'yicha adminga alohida eskalatsiya (foydalanuvchi so'rovi).
    scheduler.add_job(job_followup_admin_escalation, CronTrigger(hour=19, minute=30, timezone=TIMEZONE), id="followup-admin-escalation")
    scheduler.add_job(job_smm_sync, CronTrigger(hour="*/3", minute=15, timezone=TIMEZONE), id="smm-sync")  # obunachilar/postlar tez o'zgarmaydi, har 3 soatda yetarli
    scheduler.add_job(job_ig_dm_sync, CronTrigger(minute="*/15", timezone=TIMEZONE), id="ig-dm-sync")  # AI'siz, tez -- yangi xabar/javobsizlik tekshiruvi
    scheduler.add_job(job_ig_dm_analysis, CronTrigger(hour="*/3", minute=20, timezone=TIMEZONE), id="ig-dm-analysis")  # gpt-4o-mini, davriy, xarajatni nazorat qilish uchun
    scheduler.add_job(job_competitor_analysis, CronTrigger(hour=10, minute=0, timezone=TIMEZONE), id="competitor-analysis")
    scheduler.start()
    logger.info("Scheduler ishga tushdi (timezone=%s)", TIMEZONE)
