"""
ColdNerd License Server — Flask API for Vercel
License management + TTS character-tracking via Hume.ai
"""

from flask import Flask, request, jsonify, make_response
from upstash_redis import Redis
import os
import json
import re
import uuid
import time
import base64
import hashlib
import requests as http_requests
from datetime import datetime, timedelta

app = Flask(__name__)

# ==================== CONFIG ====================
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "changeme123").strip()
HUME_API_KEY = os.environ.get("HUME_API_KEY", "").strip()
HUME_SECRET_KEY = os.environ.get("HUME_SECRET_KEY", "").strip()
# ColdNerd Pro = our server-managed ElevenLabs API key. Stored as a Vercel
# environment variable so it is never shipped inside the desktop EXE.
ELEVENLABS_API_KEY = os.environ.get("ELEVENLABS_API_KEY", "").strip()
DEFAULT_CHAR_LIMIT = int(os.environ.get("DEFAULT_CHAR_LIMIT", os.environ.get("DEFAULT_WORD_LIMIT", "5000")))
DEFAULT_LEAD_LIMIT = int(os.environ.get("DEFAULT_LEAD_LIMIT", "999999999"))
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "").strip()

TIERS = {
    "trial": {
        "name": "Trial", "max_machines": 1,
        "features": ["home_feed_warmup"],
        "max_profiles": 1, "duration_days": 14, "price": 0,
        "dm_limit_monthly": 500, "dm_limit_daily_per_account": 30,
        "show_dm_warning": True,
    },
    # ── Live plans (Whop product mapping) ───────────────────────────
    "starter": {
        "name": "Starter", "max_machines": 1,
        "features": [
            "home_feed_warmup", "reels_warmup", "story_warmup",
            "keyword_search", "profile_visit", "dm_outreach",
        ],
        "max_profiles": 3, "duration_days": 30, "price": 27,
        "dm_limit_monthly": 3000, "dm_limit_daily_per_account": 0,
        "show_dm_warning": False,
    },
    "growth": {
        "name": "Growth", "max_machines": 3,
        "features": [
            "home_feed_warmup", "reels_warmup", "story_warmup",
            "keyword_search", "profile_visit", "dm_outreach",
            "unlimited_dms",
        ],
        "max_profiles": 15, "duration_days": 30, "price": 67,
        "dm_limit_monthly": 0, "dm_limit_daily_per_account": 0,
        "show_dm_warning": False,
    },
    "agency_pro": {
        "name": "Agency Pro", "max_machines": 10,
        "features": [
            "home_feed_warmup", "reels_warmup", "story_warmup",
            "keyword_search", "profile_visit", "dm_outreach",
            "unlimited_dms", "voice_notes", "unlimited_profiles",
        ],
        "max_profiles": 9999, "duration_days": 30, "price": 197,
        "dm_limit_monthly": 0, "dm_limit_daily_per_account": 0,
        "show_dm_warning": False,
    },
    # ── Legacy aliases (kept so existing keys still validate) ───────
    "basic": {
        "name": "Starter", "max_machines": 1,
        "features": [
            "home_feed_warmup", "reels_warmup", "story_warmup",
            "keyword_search", "profile_visit", "dm_outreach",
        ],
        "max_profiles": 3, "duration_days": 30, "price": 27,
        "dm_limit_monthly": 3000, "dm_limit_daily_per_account": 0,
        "show_dm_warning": False,
    },
    "pro": {
        "name": "Growth", "max_machines": 3,
        "features": [
            "home_feed_warmup", "reels_warmup", "story_warmup",
            "keyword_search", "profile_visit", "dm_outreach",
            "unlimited_dms",
        ],
        "max_profiles": 15, "duration_days": 30, "price": 67,
        "dm_limit_monthly": 0, "dm_limit_daily_per_account": 0,
        "show_dm_warning": False,
    },
    "agency": {
        "name": "Agency Pro", "max_machines": 10,
        "features": [
            "home_feed_warmup", "reels_warmup", "story_warmup",
            "keyword_search", "profile_visit", "dm_outreach",
            "unlimited_dms", "voice_notes", "unlimited_profiles",
        ],
        "max_profiles": 9999, "duration_days": 30, "price": 197,
        "dm_limit_monthly": 0, "dm_limit_daily_per_account": 0,
        "show_dm_warning": False,
    },
}

# ==================== HELPERS ====================

def get_redis():
    return Redis(
        url=os.environ.get("UPSTASH_REDIS_REST_URL", "").strip(),
        token=os.environ.get("UPSTASH_REDIS_REST_TOKEN", "").strip(),
    )


def generate_key():
    parts = [uuid.uuid4().hex[:4].upper() for _ in range(4)]
    return f"IGTOOL-{'-'.join(parts)}"


def verify_admin(req):
    pw = req.headers.get("X-Admin-Password", "")
    if not pw:
        pw = (req.get_json(silent=True) or {}).get("admin_password", "")
    return pw == ADMIN_PASSWORD


def cors(data, status=200):
    resp = jsonify(data)
    resp.status_code = status
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Admin-Password"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS, DELETE"
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp


def get_lic(r, k):
    raw = r.get(f"license:{k}")
    if not raw:
        return None
    return json.loads(raw) if isinstance(raw, str) else raw


# ── Version manifest (auto-update) ───────────────────────────────────
# Stored under Redis key ``version:manifest`` so the seller can update it
# without redeploying the license server. The desktop tool's updater
# polls /api/version and acts on whatever the admin set here.
_DEFAULT_VERSION_MANIFEST = {
    "version":       "2.0.0",
    "url":           "",
    "sha256":        "",
    "min_supported": "2.0.0",
    "notes":         "",
    "mandatory":     False,
}


# White-label builds (e.g. XMark) poll /api/version?brand=<brand> and get their
# own manifest, stored under ``version:manifest:<brand>``. A brand nobody has
# published yet answers version 0.0.0, so its apps see no update.
_DEFAULT_BRAND_MANIFEST = dict(_DEFAULT_VERSION_MANIFEST, version="0.0.0", min_supported="0.0.0")
_WL_BRANDS_KEY = "wl:brands"


def _brand_slug(value) -> str:
    """'XMark' → 'xmark'; '' / 'coldnerd' → '' (the main ColdNerd manifest)."""
    slug = re.sub(r"[^a-z0-9-]", "", str(value or "").strip().lower())[:40]
    return "" if slug in ("", "coldnerd") else slug


def _manifest_key(brand: str = "") -> str:
    return f"version:manifest:{brand}" if brand else "version:manifest"


def get_version_manifest(r, brand: str = "") -> dict:
    default = _DEFAULT_BRAND_MANIFEST if brand else _DEFAULT_VERSION_MANIFEST
    raw = r.get(_manifest_key(brand))
    if not raw:
        return dict(default)
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        merged = dict(default)
        merged.update(data or {})
        return merged
    except Exception:
        return dict(default)


def save_version_manifest(r, manifest: dict, brand: str = "") -> None:
    r.set(_manifest_key(brand), json.dumps(manifest))
    if brand:
        brands = get_wl_brands(r)
        if brand not in brands:
            brands.append(brand)
            r.set(_WL_BRANDS_KEY, json.dumps(sorted(brands)))


def get_wl_brands(r) -> list:
    raw = r.get(_WL_BRANDS_KEY)
    try:
        data = json.loads(raw) if isinstance(raw, str) else (raw or [])
        return [b for b in data if isinstance(b, str)]
    except Exception:
        return []


@app.route("/api/version", methods=["GET", "OPTIONS"])
def api_version():
    """Public manifest the desktop EXE polls for auto-updates.

    Returns a JSON document::

        { "version": "2.1.0",
          "url":     "https://github.com/.../ColdNerd.exe",
          "sha256":  "abc123…",
          "notes":   "What's new",
          "mandatory": false }
    """
    if request.method == "OPTIONS":
        return cors({}, 200)
    brand = _brand_slug(request.args.get("brand", ""))
    try:
        r = get_redis()
        m = get_version_manifest(r, brand)
    except Exception:
        m = dict(_DEFAULT_BRAND_MANIFEST if brand else _DEFAULT_VERSION_MANIFEST)
    return cors(m, 200)


@app.route("/api/admin/version", methods=["POST", "OPTIONS"])
def admin_set_version():
    """Admin-only: replace the auto-update manifest.

    Body fields: version, url, sha256, min_supported, notes, mandatory.
    Any field omitted falls back to the existing value.
    """
    if request.method == "OPTIONS":
        return cors({}, 200)
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    d = request.get_json(silent=True) or {}
    r = get_redis()
    brand = _brand_slug(d.get("brand", ""))     # set → a white-label brand's own manifest
    cur = get_version_manifest(r, brand)
    for k in ("version", "url", "sha256", "min_supported", "notes"):
        if k in d and d[k] is not None:
            cur[k] = str(d[k]).strip()
    if "mandatory" in d:
        cur["mandatory"] = bool(d["mandatory"])
    if not cur.get("version") or not cur.get("url"):
        return cors({"success": False, "error": "version and url are required"}, 400)
    if brand:
        cur["published_at"] = int(time.time())
    save_version_manifest(r, cur, brand)
    return cors({"success": True, "manifest": cur, "brand": brand})


@app.route("/api/admin/whitelabel", methods=["GET", "OPTIONS"])
def admin_whitelabel_list():
    """Admin-only: every white-label brand and its live update manifest."""
    if request.method == "OPTIONS":
        return cors({}, 200)
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    r = get_redis()
    brands = [{"brand": b, "manifest": get_version_manifest(r, b)} for b in get_wl_brands(r)]
    return cors({"success": True, "brands": brands})


def save_lic(r, k, d):
    r.set(f"license:{k}", json.dumps(d))


def get_tts(r, k):
    raw = r.get(f"tts:{k}")
    if not raw:
        return None
    return json.loads(raw) if isinstance(raw, str) else raw


def save_tts(r, k, d):
    r.set(f"tts:{k}", json.dumps(d))


def get_tts_config(r):
    raw = r.get("tts:config")
    if raw:
        cfg = json.loads(raw) if isinstance(raw, str) else raw
        # Migrate old key name
        if "default_word_limit" in cfg and "default_char_limit" not in cfg:
            cfg["default_char_limit"] = cfg.pop("default_word_limit")
        return cfg
    return {"default_char_limit": DEFAULT_CHAR_LIMIT}


def _migrate_tts_usage(u: dict) -> dict:
    """Migrate old word-based keys to char-based keys in TTS usage records."""
    if "words_used" in u and "chars_used" not in u:
        u["chars_used"] = u.pop("words_used")
    if "words_limit" in u and "chars_limit" not in u:
        u["chars_limit"] = u.pop("words_limit")
    return u


def count_chars(text):
    return len(text)


# ── Lead-scraping quotas (per license, admin-controlled) ───────────────
# Stored in Redis as:
#   leads:{key}            -> {"leads_used": N, "leads_limit": M, "created_at": ts}

def get_leads(r, k):
    raw = r.get(f"leads:{k}")
    if not raw:
        return None
    return json.loads(raw) if isinstance(raw, str) else raw


def save_leads(r, k, d):
    r.set(f"leads:{k}", json.dumps(d))


def get_leads_or_default(r, k):
    rec = get_leads(r, k)
    if not rec:
        rec = {
            "leads_used": 0,
            "leads_limit": DEFAULT_LEAD_LIMIT,
            "created_at": time.time(),
        }
    else:
        # Upgrade old records that had the previous 10k default
        # to the new effectively-unlimited default.
        if int(rec.get("leads_limit", 0)) == 10000:
            rec["leads_limit"] = DEFAULT_LEAD_LIMIT
            save_leads(r, k, rec)
    return rec


def ts_human(ts):
    if not ts:
        return "N/A"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


# ==================== USAGE TRACKING ====================
# Per-key DM counters with monthly + per-account-daily granularity.
# Redis keys:
#   usage:{key}:dm_month:{YYYY-MM}        -> total DMs sent this month
#   usage:{key}:dm_day:{account}:{YYYYMMDD} -> DMs from this account today
#   usage:{key}:lifetime_dms              -> all-time DM total

def _month_bucket() -> str:
    return datetime.now().strftime("%Y-%m")

def _day_bucket() -> str:
    return datetime.now().strftime("%Y%m%d")

def _safe_account(acct: str) -> str:
    """Sanitize username for use in a Redis key."""
    s = (acct or "default").strip().lstrip("@") or "default"
    return "".join(c for c in s if c.isalnum() or c in "._-")[:64]


def get_usage_stats(r, key: str, tier_info: dict) -> dict:
    """Return current monthly + lifetime DM usage for a key."""
    month = _month_bucket()
    monthly_used = 0
    try:
        v = r.get(f"usage:{key}:dm_month:{month}")
        monthly_used = int(v) if v else 0
    except Exception:
        monthly_used = 0
    lifetime = 0
    try:
        v = r.get(f"usage:{key}:lifetime_dms")
        lifetime = int(v) if v else 0
    except Exception:
        lifetime = 0
    return {
        "month": month,
        "dms_used_month": monthly_used,
        "dms_limit_month": int(tier_info.get("dm_limit_monthly", 0) or 0),
        "dms_used_lifetime": lifetime,
    }


def get_account_daily(r, key: str, account: str) -> int:
    try:
        v = r.get(f"usage:{key}:dm_day:{_safe_account(account)}:{_day_bucket()}")
        return int(v) if v else 0
    except Exception:
        return 0


@app.route("/api/usage/check", methods=["POST", "OPTIONS"])
def usage_check():
    """Return current DM/account usage for a key without recording anything."""
    d = request.get_json(silent=True) or {}
    key = d.get("key", "").strip()
    account = d.get("account", "").strip()  # optional IG username
    if not key:
        return cors({"ok": False, "error": "Missing key"}, 400)

    r = get_redis()
    lic = get_lic(r, key)
    if not lic:
        return cors({"ok": False, "error": "Invalid key"})
    tier = lic.get("tier", "trial")
    ti = TIERS.get(tier, TIERS["trial"])

    stats = get_usage_stats(r, key, ti)
    daily_for_account = get_account_daily(r, key, account) if account else 0

    monthly_remaining = -1
    if stats["dms_limit_month"] > 0:
        monthly_remaining = max(0, stats["dms_limit_month"] - stats["dms_used_month"])

    return cors({
        "ok": True,
        "tier": tier,
        "tier_name": ti["name"],
        "dm_limit_monthly":          ti.get("dm_limit_monthly", 0),
        "dm_limit_daily_per_account":ti.get("dm_limit_daily_per_account", 0),
        "show_dm_warning":           ti.get("show_dm_warning", False),
        "max_profiles":              ti.get("max_profiles", 1),
        "dms_used_month":            stats["dms_used_month"],
        "dms_used_lifetime":         stats["dms_used_lifetime"],
        "dms_remaining_month":       monthly_remaining,
        "dms_used_today_for_account":daily_for_account,
        "active_machines":           len(lic.get("machines", [])),
    })


# ── Per-license lifetime activity counters ─────────────────────────────
# These are independent of the admin-capped quotas (leads_limit) and only
# ever go up. They power the admin dashboard's "Scraped" / "AI Scraped" /
# "Messages Generated" columns so the seller can see total work performed
# under each key, even after they top up the quota.
#
# Redis keys:
#   usage:{key}:scrapes_lifetime       -> total profiles scraped
#   usage:{key}:ai_scrapes_lifetime    -> total profiles AI-classified
#   usage:{key}:messages_lifetime      -> total messages generated by Msg Gen

def _get_lifetime_counter(r, key: str, suffix: str) -> int:
    try:
        v = r.get(f"usage:{key}:{suffix}")
        return int(v) if v else 0
    except Exception:
        return 0


def _bump_lifetime_counter(r, key: str, suffix: str, count: int) -> int:
    """Atomic incrby for a per-license lifetime counter; returns new value."""
    if count <= 0:
        return _get_lifetime_counter(r, key, suffix)
    try:
        new_val = r.incrby(f"usage:{key}:{suffix}", int(count))
        return int(new_val) if new_val else 0
    except Exception:
        return _get_lifetime_counter(r, key, suffix)


@app.route("/api/usage/activity", methods=["POST", "OPTIONS"])
def usage_activity():
    """Increment one or more per-license lifetime activity counters.

    Body::

        { "key": "...",
          "scrapes":     <int>,   # profiles scraped (raw)
          "ai_scrapes":  <int>,   # profiles AI-classified
          "messages":    <int> }  # comments/DMs generated by Msg Gen

    Any counter omitted (or <= 0) is left untouched. Returns the new
    lifetime totals for all three so the client can update its UI.
    """
    if request.method == "OPTIONS":
        return cors({}, 200)

    d = request.get_json(silent=True) or {}
    key = (d.get("key") or "").strip()
    if not key:
        return cors({"success": False, "error": "Missing key"}, 400)

    r = get_redis()
    lic = get_lic(r, key)
    if not lic:
        return cors({"success": False, "error": "Invalid license key"}, 401)

    scrapes    = int(d.get("scrapes")    or 0)
    ai_scrapes = int(d.get("ai_scrapes") or 0)
    messages   = int(d.get("messages")   or 0)

    new_scrapes    = _bump_lifetime_counter(r, key, "scrapes_lifetime",    scrapes)
    new_ai_scrapes = _bump_lifetime_counter(r, key, "ai_scrapes_lifetime", ai_scrapes)
    new_messages   = _bump_lifetime_counter(r, key, "messages_lifetime",   messages)
    _track_pc(r, key, lic, d, {"scrapes": scrapes, "ai_scrapes": ai_scrapes, "messages": messages})

    # Track daily totals for the admin dashboard charts
    day = _day_bucket()
    if scrapes > 0:
        try: r.incrby(f"scrapes:daily:{day}", scrapes)
        except Exception: pass
    if ai_scrapes > 0:
        try: r.incrby(f"ai_scrapes:daily:{day}", ai_scrapes)
        except Exception: pass
    if messages > 0:
        try: r.incrby(f"messages:daily:{day}", messages)
        except Exception: pass

    return cors({
        "success": True,
        "scrapes_lifetime":    new_scrapes,
        "ai_scrapes_lifetime": new_ai_scrapes,
        "messages_lifetime":   new_messages,
    })


@app.route("/api/usage/dm-sent", methods=["POST", "OPTIONS"])
def usage_dm_sent():
    """Record DMs sent. Increments monthly + per-account-daily counters.

    Body: { key, account, count?=1 }
    Returns updated counters + whether further sends are allowed.
    """
    d = request.get_json(silent=True) or {}
    key = d.get("key", "").strip()
    account = d.get("account", "").strip()
    count = int(d.get("count", 1) or 1)
    if not key:
        return cors({"ok": False, "error": "Missing key"}, 400)
    if count <= 0:
        count = 1

    r = get_redis()
    lic = get_lic(r, key)
    if not lic:
        return cors({"ok": False, "error": "Invalid key"})
    tier = lic.get("tier", "trial")
    ti = TIERS.get(tier, TIERS["trial"])

    month = _month_bucket()
    day = _day_bucket()
    acct = _safe_account(account) if account else "default"

    # Atomic increments — Upstash supports incrby
    monthly_key = f"usage:{key}:dm_month:{month}"
    daily_key   = f"usage:{key}:dm_day:{acct}:{day}"
    lifetime_key = f"usage:{key}:lifetime_dms"
    # Global daily counter (used by admin dashboard chart)
    global_day_key = f"dms:daily:{day}"

    try:
        new_monthly  = r.incrby(monthly_key, count)
        new_daily    = r.incrby(daily_key, count)
        new_lifetime = r.incrby(lifetime_key, count)
        try:
            r.incrby(global_day_key, count)
        except Exception:
            pass
        # Expire monthly counter ~40 days, daily ~2 days (auto-cleanup)
        try:
            r.expire(monthly_key, 60 * 60 * 24 * 40)
            r.expire(daily_key,   60 * 60 * 24 * 2)
            r.expire(global_day_key, 60 * 60 * 24 * 60)
        except Exception:
            pass
    except Exception as e:
        return cors({"ok": False, "error": f"Counter update failed: {e}"})
    _track_pc(r, key, lic, d, {"dms": count})

    monthly_limit = int(ti.get("dm_limit_monthly", 0) or 0)
    daily_limit   = int(ti.get("dm_limit_daily_per_account", 0) or 0)
    monthly_remaining = -1
    if monthly_limit > 0:
        monthly_remaining = max(0, monthly_limit - int(new_monthly))

    return cors({
        "ok": True,
        "dms_used_month":            int(new_monthly),
        "dm_limit_monthly":          monthly_limit,
        "dms_remaining_month":       monthly_remaining,
        "dms_used_today_for_account":int(new_daily),
        "dm_limit_daily_per_account":daily_limit,
        "dms_used_lifetime":         int(new_lifetime),
        "monthly_limit_reached":     (monthly_limit > 0 and int(new_monthly) >= monthly_limit),
        "daily_limit_reached":       (daily_limit > 0 and int(new_daily) >= daily_limit),
    })


# ==================== PER-PC TRACKING (customer portal) ====================
# Everything a desktop app reports is also counted per PC (hwid) so a
# customer can see what each of their PCs did. Compact layout, one hash per
# key per month, so a portal load costs a handful of Redis calls:
#   pcmon:{key}:{YYYY-MM}  hash  "{DD}|{hwid}|{metric}" -> count  (100-day TTL)
#   pctot:{key}            hash  "{hwid}|{metric}"      -> lifetime count
#   pcmeta:{key}           hash  hwid -> JSON {name, version}
#   pcseen:{key}           hash  hwid -> last report (epoch seconds)
#   pcrun:{key}            hash  hwid -> JSON list of tools running (heartbeat)
#   pcruns:{key}           list  recent finished runs (JSON), newest first, max 200
# Old app builds send no hwid; their reports go to the key's only machine,
# or to "unknown" when the key has several.

PC_METRICS = (
    "scrapes", "ai_scrapes", "messages", "dms", "followups",
    "dm_sessions", "dm_minutes", "warmup_sessions", "warmup_minutes",
    "scrape_sessions", "scrape_minutes", "msggen_sessions", "msggen_minutes",
    "followup_sessions", "followup_minutes",
)
_SESSION_METRICS = {
    "dm_outreach":        ("dm_sessions", "dm_minutes"),
    "warmup":             ("warmup_sessions", "warmup_minutes"),
    "scraper":            ("scrape_sessions", "scrape_minutes"),
    "suggestion_scraper": ("scrape_sessions", "scrape_minutes"),
    "message_generator":  ("msggen_sessions", "msggen_minutes"),
    "followup":           ("followup_sessions", "followup_minutes"),
}
PC_ONLINE_SECONDS = 20 * 60


def _safe_hwid(h: str) -> str:
    return "".join(c for c in (h or "") if c.isalnum())[:64]


def _pc_hwid(lic: dict, hwid: str) -> str:
    hwid = _safe_hwid(hwid)
    if hwid:
        return hwid
    machines = lic.get("machines", [])
    if len(machines) == 1:
        return _safe_hwid(machines[0].get("hwid", "")) or "unknown"
    return "unknown"


def _touch_pc(r, key: str, hwid: str, d: dict) -> None:
    r.hset(f"pcseen:{key}", hwid, str(int(time.time())))
    name = str(d.get("machine_name") or "").strip()[:120]
    if name:
        r.hset(f"pcmeta:{key}", hwid, json.dumps({
            "name": name, "version": str(d.get("version") or "")[:20],
        }))


def _track_pc(r, key: str, lic: dict, d: dict, metrics: dict) -> None:
    """Add per-PC counts for one report. Never raises: tracking must not
    break the endpoint it is attached to."""
    try:
        hwid = _pc_hwid(lic, d.get("hwid", ""))
        now = datetime.now()
        mon_key = f"pcmon:{key}:{now.strftime('%Y-%m')}"
        wrote = False
        for metric, value in metrics.items():
            value = int(value or 0)
            if metric not in PC_METRICS or value <= 0:
                continue
            r.hincrby(mon_key, f"{now.strftime('%d')}|{hwid}|{metric}", value)
            r.hincrby(f"pctot:{key}", f"{hwid}|{metric}", value)
            wrote = True
        if wrote:
            r.expire(mon_key, 60 * 60 * 24 * 100)
        _touch_pc(r, key, hwid, d)
    except Exception as e:
        print(f"[PC-TRACK] {key}: {e}")


@app.route("/api/usage/session", methods=["POST", "OPTIONS"])
def usage_session():
    """A finished run on one PC (DM outreach, warmup, scraper, ...).

    Body: { key, hwid, machine_name, version, tool, status, items, duration_sec }
    """
    if request.method == "OPTIONS":
        return cors({}, 200)
    d = request.get_json(silent=True) or {}
    key = (d.get("key") or "").strip()
    tool = str(d.get("tool") or "").strip()
    if not key or tool not in _SESSION_METRICS:
        return cors({"success": False, "error": "Missing key or unknown tool"}, 400)
    r = get_redis()
    lic = get_lic(r, key)
    if not lic:
        return cors({"success": False, "error": "Invalid license key"}, 401)

    items = max(0, int(d.get("items") or 0))
    duration = max(0.0, float(d.get("duration_sec") or 0))
    count_metric, minutes_metric = _SESSION_METRICS[tool]
    metrics = {count_metric: 1, minutes_metric: int(round(duration / 60))}
    if tool == "followup":
        metrics["followups"] = items
    _track_pc(r, key, lic, d, metrics)
    try:
        r.lpush(f"pcruns:{key}", json.dumps({
            "hwid": _pc_hwid(lic, d.get("hwid", "")), "tool": tool,
            "status": str(d.get("status") or "")[:20], "items": items,
            "duration_sec": int(duration), "at": int(time.time()),
        }))
        r.ltrim(f"pcruns:{key}", 0, 199)
    except Exception:
        pass
    return cors({"success": True})


@app.route("/api/usage/heartbeat", methods=["POST", "OPTIONS"])
def usage_heartbeat():
    """Periodic "this PC is online" ping with the tools currently running.

    Body: { key, hwid, machine_name, version, running: ["dm_outreach", ...] }
    """
    if request.method == "OPTIONS":
        return cors({}, 200)
    d = request.get_json(silent=True) or {}
    key = (d.get("key") or "").strip()
    if not key:
        return cors({"success": False, "error": "Missing key"}, 400)
    r = get_redis()
    lic = get_lic(r, key)
    if not lic:
        return cors({"success": False, "error": "Invalid license key"}, 401)
    hwid = _pc_hwid(lic, d.get("hwid", ""))
    running = [str(t)[:30] for t in (d.get("running") or []) if t][:10]
    try:
        _touch_pc(r, key, hwid, d)
        r.hset(f"pcrun:{key}", hwid, json.dumps(running))
    except Exception as e:
        return cors({"success": False, "error": str(e)}, 500)
    return cors({"success": True})


# ==================== CUSTOMERS & PORTAL ====================
# A customer groups license keys and gets a private access code for /portal.
#   customer:{id}        JSON {id, name, keys, code_hash, created_at}
#   customers:index      set of customer ids
#   custcode:{sha256}    -> customer id

def _code_hash(code: str) -> str:
    return hashlib.sha256((code or "").strip().upper().encode()).hexdigest()


def _new_portal_code() -> str:
    return "-".join(uuid.uuid4().hex[:4].upper() for _ in range(4))


def _get_customer(r, cid: str):
    raw = r.get(f"customer:{cid}")
    if not raw:
        return None
    return json.loads(raw) if isinstance(raw, str) else raw


def _save_customer(r, cust: dict) -> None:
    r.set(f"customer:{cust['id']}", json.dumps(cust))
    r.sadd("customers:index", cust["id"])


def _hgetall(r, k: str) -> dict:
    try:
        v = r.hgetall(k) or {}
    except Exception:
        return {}
    if isinstance(v, list):
        v = dict(zip(v[0::2], v[1::2]))
    return v


def _mask_key(k: str) -> str:
    parts = (k or "").split("-")
    if len(parts) >= 4:
        return "-".join(parts[:2] + ["••••"] * (len(parts) - 3) + parts[-1:])
    return k[:6] + "••••" if len(k) > 6 else k


def _lic_status(lic: dict) -> str:
    if lic.get("revoked"):
        return "revoked"
    if time.time() > lic.get("expires_at", 0):
        return "expired"
    return "active"


def _portal_payload(r, cust: dict) -> dict:
    now = datetime.now()
    days = [now - timedelta(days=29 - i) for i in range(30)]
    day_index = {d.strftime("%Y-%m-%d"): i for i, d in enumerate(days)}
    months = sorted({d.strftime("%Y-%m") for d in days})
    now_ts = time.time()
    keys_out, pcs_out, runs_out = [], [], []

    for ki, key in enumerate(cust.get("keys", [])):
        lic = get_lic(r, key)
        if not lic:
            keys_out.append({"key": _mask_key(key), "missing": True})
            continue
        tier = lic.get("tier", "basic")
        ti = TIERS.get(tier, TIERS["basic"])
        dm = get_usage_stats(r, key, ti)
        machines = lic.get("machines", [])
        keys_out.append({
            "key": _mask_key(key), "tier_name": ti["name"], "status": _lic_status(lic),
            "expires_at_human": ts_human(lic.get("expires_at", 0)),
            "machines_used": len(machines),
            "machines_max": lic.get("max_machines_override") or ti["max_machines"],
            "dms_month": dm["dms_used_month"], "dm_limit_month": dm["dms_limit_month"],
            "lifetime": {
                "dms": dm["dms_used_lifetime"],
                "scrapes": _get_lifetime_counter(r, key, "scrapes_lifetime"),
                "ai_scrapes": _get_lifetime_counter(r, key, "ai_scrapes_lifetime"),
                "messages": _get_lifetime_counter(r, key, "messages_lifetime"),
            },
        })

        meta = {}
        for h, v in _hgetall(r, f"pcmeta:{key}").items():
            try:
                meta[h] = json.loads(v) if isinstance(v, str) else v
            except Exception:
                pass
        seen = _hgetall(r, f"pcseen:{key}")
        running = {}
        for h, v in _hgetall(r, f"pcrun:{key}").items():
            try:
                running[h] = json.loads(v) if isinstance(v, str) else v
            except Exception:
                running[h] = []
        totals = {}
        for f, v in _hgetall(r, f"pctot:{key}").items():
            h, _, metric = f.partition("|")
            totals.setdefault(h, {})[metric] = int(v)
        daily = {}
        for m in months:
            for f, v in _hgetall(r, f"pcmon:{key}:{m}").items():
                dd, h, metric = (f.split("|") + ["", ""])[:3]
                idx = day_index.get(f"{m}-{dd}")
                if idx is None or not metric:
                    continue
                daily.setdefault(h, {}).setdefault(metric, [0] * 30)[idx] += int(v)

        act_names = {_safe_hwid(m.get("hwid", "")): m.get("machine_name", "") for m in machines}
        order = list(act_names) + [h for h in list(meta) + list(seen) + list(totals) if h not in act_names]
        for h in dict.fromkeys(order):
            if not h:
                continue
            last_seen = int(seen.get(h) or 0)
            online = bool(last_seen) and now_ts - last_seen < PC_ONLINE_SECONDS
            name = (meta.get(h) or {}).get("name") or act_names.get(h) or (
                "Unidentified PC (older app version)" if h == "unknown" else "PC " + hashlib.sha1(h.encode()).hexdigest()[:6].upper())
            pcs_out.append({
                "id": hashlib.sha1(f"{key}|{h}".encode()).hexdigest()[:12], "name": name, "key": _mask_key(key), "key_index": ki,
                "activated": h in act_names, "version": (meta.get(h) or {}).get("version", ""),
                "last_seen": last_seen, "online": online,
                "running": (running.get(h) or []) if online else [],
                "totals": totals.get(h, {}), "daily": daily.get(h, {}),
            })

        try:
            for raw in r.lrange(f"pcruns:{key}", 0, 49) or []:
                run = json.loads(raw) if isinstance(raw, str) else raw
                h = run.get("hwid", "")
                run["pc"] = (meta.get(h) or {}).get("name") or act_names.get(h) or "PC " + hashlib.sha1(h.encode()).hexdigest()[:6].upper()
                run["key"] = _mask_key(key)
                run.pop("hwid", None)
                runs_out.append(run)
        except Exception:
            pass

    runs_out.sort(key=lambda x: x.get("at", 0), reverse=True)
    return {
        "success": True, "name": cust.get("name", ""), "generated_at": int(now_ts),
        "days": [d.strftime("%Y-%m-%d") for d in days],
        "keys": keys_out, "pcs": pcs_out, "runs": runs_out[:60],
    }


@app.route("/api/portal/login", methods=["POST", "OPTIONS"])
def portal_login():
    if request.method == "OPTIONS":
        return cors({}, 200)
    code = ((request.get_json(silent=True) or {}).get("code") or "").strip()
    if not code:
        return cors({"success": False, "error": "Enter your access code"}, 400)
    r = get_redis()
    cid = r.get(f"custcode:{_code_hash(code)}")
    cust = _get_customer(r, cid) if cid else None
    if not cust:
        return cors({"success": False, "error": "Invalid access code"}, 401)
    return cors({"success": True, "name": cust.get("name", "")})


@app.route("/api/portal/data", methods=["POST", "OPTIONS"])
def portal_data():
    """Portal data for a customer (by access code), or for any customer when
    the admin previews it (admin password + customer id)."""
    if request.method == "OPTIONS":
        return cors({}, 200)
    d = request.get_json(silent=True) or {}
    r = get_redis()
    cust = None
    if d.get("preview_id") and verify_admin(request):
        cust = _get_customer(r, str(d["preview_id"]))
    elif d.get("code"):
        cid = r.get(f"custcode:{_code_hash(d['code'])}")
        cust = _get_customer(r, cid) if cid else None
    if not cust:
        return cors({"success": False, "error": "Unauthorized"}, 401)
    return cors(_portal_payload(r, cust))


@app.route("/api/admin/customers", methods=["GET", "OPTIONS"])
def admin_customers():
    if request.method == "OPTIONS":
        return cors({}, 200)
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    r = get_redis()
    out = []
    for cid in r.smembers("customers:index") or []:
        cust = _get_customer(r, cid)
        if cust:
            out.append({"id": cust["id"], "name": cust.get("name", ""),
                        "keys": cust.get("keys", []), "created_at_human": ts_human(cust.get("created_at", 0))})
    out.sort(key=lambda c: c["name"].lower())
    return cors({"success": True, "customers": out})


@app.route("/api/admin/customers/save", methods=["POST", "OPTIONS"])
def admin_customers_save():
    """Create (no id) or update a customer. Returns the access code on create."""
    if request.method == "OPTIONS":
        return cors({}, 200)
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    d = request.get_json(silent=True) or {}
    name = str(d.get("name") or "").strip()[:80]
    keys = [str(k).strip() for k in (d.get("keys") or []) if str(k).strip()]
    if not name:
        return cors({"success": False, "error": "Customer name is required"}, 400)
    r = get_redis()
    unknown = [k for k in keys if not get_lic(r, k)]
    if unknown:
        return cors({"success": False, "error": f"Unknown license key(s): {', '.join(unknown)}"}, 400)
    cid = str(d.get("id") or "").strip()
    code = None
    if cid:
        cust = _get_customer(r, cid)
        if not cust:
            return cors({"success": False, "error": "Customer not found"}, 404)
        cust.update(name=name, keys=keys)
    else:
        cid = uuid.uuid4().hex[:10]
        code = _new_portal_code()
        cust = {"id": cid, "name": name, "keys": keys, "code_hash": _code_hash(code), "created_at": time.time()}
        r.set(f"custcode:{cust['code_hash']}", cid)
    _save_customer(r, cust)
    return cors({"success": True, "id": cid, "code": code})


@app.route("/api/admin/customers/reset-code", methods=["POST", "OPTIONS"])
def admin_customers_reset_code():
    if request.method == "OPTIONS":
        return cors({}, 200)
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    r = get_redis()
    cust = _get_customer(r, str((request.get_json(silent=True) or {}).get("id") or ""))
    if not cust:
        return cors({"success": False, "error": "Customer not found"}, 404)
    if cust.get("code_hash"):
        r.delete(f"custcode:{cust['code_hash']}")
    code = _new_portal_code()
    cust["code_hash"] = _code_hash(code)
    r.set(f"custcode:{cust['code_hash']}", cust["id"])
    _save_customer(r, cust)
    return cors({"success": True, "code": code})


@app.route("/api/admin/customers/delete", methods=["POST", "OPTIONS"])
def admin_customers_delete():
    if request.method == "OPTIONS":
        return cors({}, 200)
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    r = get_redis()
    cid = str((request.get_json(silent=True) or {}).get("id") or "")
    cust = _get_customer(r, cid)
    if not cust:
        return cors({"success": False, "error": "Customer not found"}, 404)
    if cust.get("code_hash"):
        r.delete(f"custcode:{cust['code_hash']}")
    r.delete(f"customer:{cid}")
    r.srem("customers:index", cid)
    return cors({"success": True})


# ==================== CORS PREFLIGHT ====================

@app.before_request
def handle_preflight():
    if request.method == "OPTIONS":
        resp = app.make_default_options_response()
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Admin-Password"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS, DELETE"
        return resp


# ==================== APP ENDPOINTS ====================

@app.route("/api/validate", methods=["POST", "OPTIONS"])
def validate_license():
    d = request.get_json(silent=True)
    if not d:
        return cors({"valid": False, "error": "Invalid request"}, 400)

    key = d.get("key", "").strip()
    hwid = d.get("hwid", "").strip()
    if not key or not hwid:
        return cors({"valid": False, "error": "Missing key or hwid"}, 400)

    r = get_redis()
    lic = get_lic(r, key)
    if not lic:
        return cors({"valid": False, "error": "Invalid license key"})
    if lic.get("revoked"):
        return cors({"valid": False, "error": "License has been revoked"})
    expires_at = lic.get("expires_at", 0)
    if time.time() > expires_at:
        return cors({"valid": False, "error": "License has expired"})
    if hwid not in [m["hwid"] for m in lic.get("machines", [])]:
        return cors({"valid": False, "error": "Machine not activated"})

    tier = lic.get("tier", "basic")
    ti = TIERS.get(tier, TIERS["basic"])
    lic["last_validated"] = time.time()
    save_lic(r, key, lic)

    cfg = get_tts_config(r)
    char_limit = cfg.get("default_char_limit") or cfg.get("default_word_limit") or 0
    raw_usage = get_tts(r, key) or {}
    usage = _migrate_tts_usage(raw_usage) if raw_usage else {
        "chars_used": 0, "chars_limit": char_limit,
    }

    # DM-usage stats for this key
    dm_stats = get_usage_stats(r, key, ti)
    monthly_remaining = -1
    if dm_stats["dms_limit_month"] > 0:
        monthly_remaining = max(0, dm_stats["dms_limit_month"] - dm_stats["dms_used_month"])

    # Lead-scraping quota (admin-controlled per-license cap)
    leads_rec = get_leads_or_default(r, key)
    leads_remaining = max(0, int(leads_rec["leads_limit"]) - int(leads_rec["leads_used"]))

    return cors({
        "valid": True,
        "tier": tier,
        "tier_name": ti["name"],
        "features": ti["features"],
        "max_profiles": ti["max_profiles"],
        "expires_at": expires_at,
        "expires_at_human": ts_human(expires_at),
        "tts_words_used": usage.get("chars_used", 0),
        "tts_words_limit": usage.get("chars_limit", char_limit),
        # ColdNerd Pro voice character usage (same Redis namespace as Hume tracker)
        "coldnerd_pro_chars_used":  usage.get("chars_used", 0),
        "coldnerd_pro_chars_limit": usage.get("chars_limit", char_limit),
        # Lead scraping quota (NEW)
        "leads_used":      int(leads_rec["leads_used"]),
        "leads_limit":     int(leads_rec["leads_limit"]),
        "leads_remaining": leads_remaining,
        # DM limit/usage exposed to the client app
        "dm_limit_monthly":          ti.get("dm_limit_monthly", 0),
        "dm_limit_daily_per_account":ti.get("dm_limit_daily_per_account", 0),
        "show_dm_warning":           ti.get("show_dm_warning", False),
        "dms_used_month":            dm_stats["dms_used_month"],
        "dms_remaining_month":       monthly_remaining,
        "dms_used_lifetime":         dm_stats["dms_used_lifetime"],
        "active_machines":           len(lic.get("machines", [])),
    })


@app.route("/api/activate", methods=["POST", "OPTIONS"])
def activate_license():
    d = request.get_json(silent=True)
    if not d:
        return cors({"success": False, "error": "Invalid request"}, 400)

    key = d.get("key", "").strip()
    hwid = d.get("hwid", "").strip()
    machine_name = d.get("machine_name", "Unknown")
    if not key or not hwid:
        return cors({"success": False, "error": "Missing key or hwid"}, 400)

    r = get_redis()
    lic = get_lic(r, key)
    if not lic:
        return cors({"success": False, "error": "Invalid license key"})
    if lic.get("revoked"):
        return cors({"success": False, "error": "License has been revoked"})
    expires_at = lic.get("expires_at", 0)
    if time.time() > expires_at:
        return cors({"success": False, "error": "License has expired"})

    machines = lic.get("machines", [])
    tier = lic.get("tier", "basic")
    ti = TIERS.get(tier, TIERS["basic"])
    max_m = lic.get("max_machines_override") or ti["max_machines"]

    for m in machines:
        if m["hwid"] == hwid:
            return cors({
                "success": True, "message": "Machine already activated",
                "tier": tier, "tier_name": ti["name"],
                "features": ti["features"], "max_profiles": ti["max_profiles"],
                "expires_at": expires_at,
            })

    if len(machines) >= max_m:
        return cors({"success": False, "error": f"Machine limit reached ({max_m} max)."})

    machines.append({"hwid": hwid, "machine_name": machine_name, "activated_at": time.time()})
    lic["machines"] = machines
    lic["last_validated"] = time.time()
    save_lic(r, key, lic)

    return cors({
        "success": True, "message": "Machine activated successfully",
        "tier": tier, "tier_name": ti["name"],
        "features": ti["features"], "max_profiles": ti["max_profiles"],
        "expires_at": expires_at,
    })


@app.route("/api/trial", methods=["POST", "OPTIONS"])
def create_trial():
    d = request.get_json(silent=True)
    if not d:
        return cors({"success": False, "error": "Invalid request"}, 400)

    hwid = d.get("hwid", "").strip()
    mac_hash = d.get("mac_hash", "").strip()
    machine_name = d.get("machine_name", "Unknown")
    if not hwid:
        return cors({"success": False, "error": "Missing hwid"}, 400)

    r = get_redis()
    if r.get(f"trial_hwid:{hwid}"):
        return cors({"success": False, "error": "Trial already used on this machine."})
    if mac_hash and r.get(f"trial_mac:{mac_hash}"):
        return cors({"success": False, "error": "Trial already used on this machine."})

    key = generate_key()
    ti = TIERS["trial"]
    expires_at = time.time() + (ti["duration_days"] * 86400)

    lic = {
        "key": key, "tier": "trial", "created_at": time.time(),
        "expires_at": expires_at, "revoked": False,
        "machines": [{"hwid": hwid, "machine_name": machine_name, "activated_at": time.time()}],
        "last_validated": time.time(), "notes": "Auto-generated trial",
    }
    save_lic(r, key, lic)
    r.set(f"trial_hwid:{hwid}", key)
    if mac_hash:
        r.set(f"trial_mac:{mac_hash}", key)
    r.sadd("all_license_keys", key)

    return cors({
        "success": True, "key": key, "tier": "trial",
        "tier_name": ti["name"], "features": ti["features"],
        "max_profiles": ti["max_profiles"], "expires_at": expires_at,
        "expires_at_human": ts_human(expires_at),
    })


# ==================== TTS ENDPOINTS ====================

@app.route("/api/tts/generate", methods=["POST", "OPTIONS"])
def tts_generate():
    """Generate TTS via system Hume API — tracks character usage per license."""
    d = request.get_json(silent=True)
    if not d:
        return cors({"success": False, "error": "Invalid request"}, 400)

    license_key = d.get("license_key", "").strip()
    hwid = d.get("hwid", "").strip()
    text = d.get("text", "").strip()
    voice_id = d.get("voice_id", "").strip()

    if not license_key or not hwid or not text:
        return cors({"success": False, "error": "Missing required fields"}, 400)

    r = get_redis()
    lic = get_lic(r, license_key)
    if not lic:
        return cors({"success": False, "error": "Invalid license key"}, 401)
    if lic.get("revoked"):
        return cors({"success": False, "error": "License revoked"}, 401)
    if time.time() > lic.get("expires_at", 0):
        return cors({"success": False, "error": "License expired"}, 401)
    if hwid not in [m["hwid"] for m in lic.get("machines", [])]:
        return cors({"success": False, "error": "Machine not activated"}, 401)

    char_count = count_chars(text)
    cfg = get_tts_config(r)
    default_limit = cfg.get("default_char_limit", DEFAULT_CHAR_LIMIT)

    usage = _migrate_tts_usage(get_tts(r, license_key) or {
        "chars_used": 0, "chars_limit": default_limit,
        "requests_count": 0, "last_request": 0, "created_at": time.time(),
    })

    remaining = usage["chars_limit"] - usage["chars_used"]
    if char_count > remaining:
        return cors({
            "success": False, "error": "char_limit_reached",
            "message": f"Character limit reached! You have {max(0, remaining)} characters remaining out of {usage['chars_limit']}. Contact admin for more characters.",
            "chars_used": usage["chars_used"],
            "chars_limit": usage["chars_limit"],
            "chars_remaining": max(0, remaining),
        }, 403)

    if not HUME_API_KEY:
        return cors({"success": False, "error": "TTS service not configured on server"}, 503)

    hume_voice = voice_id or "964f54e6-b1f1-4934-8363-af5060ba6980"
    try:
        hume_resp = http_requests.post(
            "https://api.hume.ai/v0/tts",
            json={
                "utterances": [{
                    "text": text,
                    "description": "Speak in a warm, casual, natural conversational tone, like a friendly person chatting",
                    "voice": {"id": hume_voice},
                }],
                "format": {"type": "mp3"},
            },
            headers={
                "X-Hume-Api-Key": HUME_API_KEY,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=90,
        )
        if hume_resp.status_code != 200:
            return cors({"success": False, "error": f"TTS API error: {hume_resp.status_code} — {hume_resp.text[:200]}"}, 502)

        audio_b64 = ""
        ct = hume_resp.headers.get("Content-Type", "")
        if "application/json" in ct:
            rd = hume_resp.json()
            if "generations" in rd and rd["generations"]:
                audio_b64 = rd["generations"][0].get("audio", "")
        else:
            audio_b64 = base64.b64encode(hume_resp.content).decode()

        if not audio_b64:
            return cors({"success": False, "error": "No audio in TTS response"}, 502)

        # Update usage
        usage["chars_used"] += char_count
        usage["requests_count"] = usage.get("requests_count", 0) + 1
        usage["last_request"] = time.time()
        save_tts(r, license_key, usage)
        r.sadd("tts:all_users", license_key)

        # Daily stats
        today = datetime.now().strftime("%Y-%m-%d")
        day_raw = r.get(f"tts:daily:{today}")
        day = json.loads(day_raw) if isinstance(day_raw, str) else (day_raw or {"chars": 0, "requests": 0})
        day["chars"] = day.get("chars", day.get("words", 0)) + char_count
        day.pop("words", None)
        day["requests"] = day.get("requests", 0) + 1
        r.set(f"tts:daily:{today}", json.dumps(day))

        return cors({
            "success": True, "audio_base64": audio_b64,
            "chars_used_now": char_count,
            "chars_used_total": usage["chars_used"],
            "chars_limit": usage["chars_limit"],
            "chars_remaining": usage["chars_limit"] - usage["chars_used"],
        })

    except http_requests.exceptions.Timeout:
        return cors({"success": False, "error": "TTS API timeout"}, 504)
    except Exception as e:
        return cors({"success": False, "error": f"TTS error: {str(e)}"}, 500)


@app.route("/api/tts/coldnerd-pro", methods=["POST", "OPTIONS"])
def tts_coldnerd_pro():
    """Generate a voice note via the server-managed ElevenLabs key.

    This is the *ColdNerd Pro Model* — the desktop app never sees the
    ElevenLabs API key. Per-license character usage is tracked under the
    same Redis namespace as the Hume tracker (so the admin's existing
    "Character Limit" controls in the dashboard work for both models).

    Request JSON:
      { license_key, hwid, text, voice_id,
        model_id?, stability?, similarity_boost?, style?,
        use_speaker_boost?, speed?, language_code?, output_format? }
    """
    d = request.get_json(silent=True)
    if not d:
        return cors({"success": False, "error": "Invalid request"}, 400)

    license_key = d.get("license_key", "").strip()
    hwid = d.get("hwid", "").strip()
    text = d.get("text", "")
    voice_id = (d.get("voice_id", "") or "").strip()

    if not license_key or not hwid or not text:
        return cors({"success": False, "error": "Missing required fields"}, 400)
    if not voice_id:
        return cors({"success": False, "error": "voice_id is required"}, 400)

    r = get_redis()
    lic = get_lic(r, license_key)
    if not lic:
        return cors({"success": False, "error": "Invalid license key"}, 401)
    if lic.get("revoked"):
        return cors({"success": False, "error": "License revoked"}, 401)
    if time.time() > lic.get("expires_at", 0):
        return cors({"success": False, "error": "License expired"}, 401)
    if hwid not in [m["hwid"] for m in lic.get("machines", [])]:
        return cors({"success": False, "error": "Machine not activated"}, 401)

    char_count = count_chars(text)
    cfg = get_tts_config(r)
    default_limit = cfg.get("default_char_limit", DEFAULT_CHAR_LIMIT)

    usage = _migrate_tts_usage(get_tts(r, license_key) or {
        "chars_used": 0, "chars_limit": default_limit,
        "requests_count": 0, "last_request": 0, "created_at": time.time(),
    })

    remaining = usage["chars_limit"] - usage["chars_used"]
    if char_count > remaining:
        return cors({
            "success": False, "error": "char_limit_reached",
            "message": (
                f"ColdNerd Pro character limit reached. You have "
                f"{max(0, remaining)} characters remaining out of "
                f"{usage['chars_limit']}. Contact admin for more."
            ),
            "chars_used": usage["chars_used"],
            "chars_limit": usage["chars_limit"],
            "chars_remaining": max(0, remaining),
        }, 403)

    if not ELEVENLABS_API_KEY:
        return cors({"success": False, "error": "ColdNerd Pro not configured on server (missing ELEVENLABS_API_KEY)."}, 503)

    # ── Build the ElevenLabs payload from client-supplied settings ──
    def _f(x, lo, hi, default):
        try:
            v = float(x) if x is not None else default
        except (TypeError, ValueError):
            v = default
        return max(lo, min(hi, v))

    model_id        = (d.get("model_id") or "eleven_multilingual_v2").strip()
    stability       = _f(d.get("stability"),         0.0, 1.0, 0.5)
    similarity      = _f(d.get("similarity_boost"),  0.0, 1.0, 0.75)
    style           = _f(d.get("style"),             0.0, 1.0, 0.0)
    speed           = _f(d.get("speed"),             0.7, 1.2, 1.0)
    speaker_boost   = bool(d.get("use_speaker_boost", True))
    language_code   = (d.get("language_code") or "").strip()
    output_format   = (d.get("output_format") or "mp3_44100_128").strip()

    # If the text has ElevenLabs v3 audio tags ([laughs] etc.) and the client
    # asked for a non-v3 model, upgrade automatically — otherwise the tags
    # come out as audible words ("open bracket laughs close bracket").
    if model_id != "eleven_v3":
        if any(tag in text.lower() for tag in (
            "[laughs]", "[laugh]", "[chuckles]", "[chuckle]", "[sighs]", "[sigh]",
            "[whispers]", "[gasps]", "[pause]", "[excited]", "[happy]", "[sad]",
            "[angry]", "[breathes]", "[clears throat]",
        )):
            model_id = "eleven_v3"

    payload = {
        "text": text,
        "model_id": model_id,
        "voice_settings": {
            "stability": stability,
            "similarity_boost": similarity,
            "style": style,
            "use_speaker_boost": speaker_boost,
            "speed": speed,
        },
    }
    if language_code:
        payload["language_code"] = language_code

    el_url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    query = f"?output_format={output_format}" if output_format else ""

    try:
        el_resp = http_requests.post(
            el_url + query,
            json=payload,
            headers={
                "xi-api-key": ELEVENLABS_API_KEY,
                "accept": "audio/mpeg",
                "Content-Type": "application/json",
            },
            timeout=120,
        )
        if el_resp.status_code == 401:
            return cors({"success": False, "error": "ColdNerd Pro key rejected by ElevenLabs (admin: rotate ELEVENLABS_API_KEY)."}, 502)
        if el_resp.status_code == 402:
            return cors({"success": False, "error": "ColdNerd Pro quota exhausted on the ElevenLabs side (admin must top up)."}, 502)
        if el_resp.status_code == 422 and model_id == "eleven_v3":
            # Retry on multilingual_v2 (server-side fallback when v3 rejects tags)
            payload["model_id"] = "eleven_multilingual_v2"
            el_resp = http_requests.post(
                el_url + query,
                json=payload,
                headers={
                    "xi-api-key": ELEVENLABS_API_KEY,
                    "accept": "audio/mpeg",
                    "Content-Type": "application/json",
                },
                timeout=120,
            )
        if el_resp.status_code != 200:
            return cors({"success": False, "error": f"ElevenLabs API error: {el_resp.status_code} — {el_resp.text[:200]}"}, 502)

        audio_b64 = base64.b64encode(el_resp.content).decode()

        # Update usage
        usage["chars_used"] += char_count
        usage["requests_count"] = usage.get("requests_count", 0) + 1
        usage["last_request"] = time.time()
        save_tts(r, license_key, usage)
        r.sadd("tts:all_users", license_key)

        # Daily stats (shared with Hume so the admin chart shows total
        # ColdNerd voice consumption).
        today = datetime.now().strftime("%Y-%m-%d")
        day_raw = r.get(f"tts:daily:{today}")
        day = json.loads(day_raw) if isinstance(day_raw, str) else (day_raw or {"chars": 0, "requests": 0})
        day["chars"] = day.get("chars", day.get("words", 0)) + char_count
        day.pop("words", None)
        day["requests"] = day.get("requests", 0) + 1
        r.set(f"tts:daily:{today}", json.dumps(day))

        return cors({
            "success": True,
            "audio_base64": audio_b64,
            "model_used": payload["model_id"],
            "chars_used_now": char_count,
            "chars_used_total": usage["chars_used"],
            "chars_limit": usage["chars_limit"],
            "chars_remaining": usage["chars_limit"] - usage["chars_used"],
        })

    except http_requests.exceptions.Timeout:
        return cors({"success": False, "error": "ColdNerd Pro request timed out (ElevenLabs)."}, 504)
    except Exception as e:
        return cors({"success": False, "error": f"ColdNerd Pro error: {str(e)}"}, 500)


# ==================== LEAD-SCRAPING QUOTA ENDPOINTS ====================

@app.route("/api/leads/check", methods=["POST", "OPTIONS"])
def leads_check():
    """Report lead-scraping usage + remaining for a license key."""
    d = request.get_json(silent=True) or {}
    key = d.get("key", "").strip()
    if not key:
        return cors({"success": False, "error": "Missing key"}, 400)
    r = get_redis()
    lic = get_lic(r, key)
    if not lic:
        return cors({"success": False, "error": "Invalid license key"}, 401)
    rec = get_leads_or_default(r, key)
    remaining = max(0, int(rec["leads_limit"]) - int(rec["leads_used"]))
    return cors({
        "success": True,
        "leads_used": int(rec["leads_used"]),
        "leads_limit": int(rec["leads_limit"]),
        "leads_remaining": remaining,
    })


@app.route("/api/leads/record", methods=["POST", "OPTIONS"])
def leads_record():
    """Increment lead-scraping counter for a license key.

    Body: { key, count }

    Returns updated counters and a ``limit_reached`` flag the client should
    use to stop further scraping.
    """
    d = request.get_json(silent=True) or {}
    key = d.get("key", "").strip()
    hwid = d.get("hwid", "").strip()
    count = int(d.get("count", 0) or 0)
    if not key or count <= 0:
        return cors({"success": False, "error": "Missing key or invalid count"}, 400)

    r = get_redis()
    lic = get_lic(r, key)
    if not lic:
        return cors({"success": False, "error": "Invalid license key"}, 401)
    if lic.get("revoked") or time.time() > lic.get("expires_at", 0):
        return cors({"success": False, "error": "License inactive"}, 401)
    if hwid and hwid not in [m["hwid"] for m in lic.get("machines", [])]:
        return cors({"success": False, "error": "Machine not activated"}, 401)

    rec = get_leads_or_default(r, key)
    rec["leads_used"] = int(rec.get("leads_used", 0)) + count
    rec["last_recorded"] = time.time()
    save_leads(r, key, rec)
    r.sadd("leads:all_users", key)

    remaining = max(0, int(rec["leads_limit"]) - int(rec["leads_used"]))
    return cors({
        "success": True,
        "leads_used": int(rec["leads_used"]),
        "leads_limit": int(rec["leads_limit"]),
        "leads_remaining": remaining,
        "limit_reached": remaining <= 0,
    })


@app.route("/api/tts/check", methods=["POST", "OPTIONS"])
def tts_check():
    """Check TTS character balance for a license key."""
    d = request.get_json(silent=True)
    if not d:
        return cors({"success": False, "error": "Invalid request"}, 400)

    license_key = d.get("license_key", "").strip()
    if not license_key:
        return cors({"success": False, "error": "Missing license_key"}, 400)

    r = get_redis()
    lic = get_lic(r, license_key)
    if not lic:
        return cors({"success": False, "error": "Invalid license key"}, 401)

    cfg = get_tts_config(r)
    usage = _migrate_tts_usage(get_tts(r, license_key) or {
        "chars_used": 0,
        "chars_limit": cfg.get("default_char_limit", DEFAULT_CHAR_LIMIT),
        "requests_count": 0,
    })

    return cors({
        "success": True,
        "chars_used": usage["chars_used"],
        "chars_limit": usage["chars_limit"],
        "chars_remaining": usage["chars_limit"] - usage["chars_used"],
        "requests_count": usage.get("requests_count", 0),
    })


# ==================== ADMIN ENDPOINTS ====================

@app.route("/api/admin/generate", methods=["POST", "OPTIONS"])
def admin_generate():
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)

    d = request.get_json(silent=True) or {}
    tier = d.get("tier", "basic")
    duration_days = int(d.get("duration_days", 30))
    max_machines = int(d.get("max_machines", 0))
    notes = d.get("notes", "")

    if tier not in TIERS:
        return cors({"success": False, "error": f"Invalid tier: {tier}"}, 400)

    ti = TIERS[tier]
    if max_machines <= 0:
        max_machines = ti["max_machines"]

    key = generate_key()
    expires_at = time.time() + (duration_days * 86400)

    lic = {
        "key": key, "tier": tier, "created_at": time.time(),
        "expires_at": expires_at, "revoked": False, "machines": [],
        "max_machines_override": max_machines if max_machines != ti["max_machines"] else None,
        "last_validated": None, "notes": notes,
    }
    r = get_redis()
    save_lic(r, key, lic)
    r.sadd("all_license_keys", key)

    return cors({
        "success": True, "key": key, "tier": tier,
        "tier_name": ti["name"], "expires_at": expires_at,
        "expires_at_human": ts_human(expires_at), "max_machines": max_machines,
    })


@app.route("/api/admin/keys", methods=["GET", "OPTIONS"])
def admin_list_keys():
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)

    r = get_redis()
    all_keys = r.smembers("all_license_keys")
    if not all_keys:
        return cors({"success": True, "keys": []})

    keys_data = []
    for key in all_keys:
        lic = get_lic(r, key)
        if not lic:
            continue
        tier = lic.get("tier", "basic")
        ti = TIERS.get(tier, TIERS["basic"])
        exp = lic.get("expires_at", 0)
        status = "revoked" if lic.get("revoked") else ("expired" if time.time() > exp else "active")
        # DM usage stats
        try:
            stats = get_usage_stats(r, key, ti)
            dms_used_month   = stats["dms_used_month"]
            dms_lifetime     = stats["dms_used_lifetime"]
            dm_limit_monthly = stats["dms_limit_month"]
        except Exception:
            dms_used_month = 0
            dms_lifetime = 0
            dm_limit_monthly = int(ti.get("dm_limit_monthly", 0) or 0)
        # Lead-scraping usage (admin can cap per license)
        try:
            lrec = get_leads(r, key) or {}
            leads_used  = int(lrec.get("leads_used", 0))
            leads_limit = int(lrec.get("leads_limit", DEFAULT_LEAD_LIMIT))
        except Exception:
            leads_used = 0
            leads_limit = DEFAULT_LEAD_LIMIT
        # ColdNerd Pro voice character usage (shares TTS namespace with Hume)
        try:
            tts_rec = _migrate_tts_usage(get_tts(r, key) or {})
            cn_pro_used  = int(tts_rec.get("chars_used", 0)) if tts_rec else 0
            cn_pro_limit = int(tts_rec.get("chars_limit", DEFAULT_CHAR_LIMIT)) if tts_rec else DEFAULT_CHAR_LIMIT
        except Exception:
            cn_pro_used = 0
            cn_pro_limit = DEFAULT_CHAR_LIMIT
        # Lifetime activity counters (scrape / AI scrape / message generation).
        scrapes_lt    = _get_lifetime_counter(r, key, "scrapes_lifetime")
        ai_scrapes_lt = _get_lifetime_counter(r, key, "ai_scrapes_lifetime")
        messages_lt   = _get_lifetime_counter(r, key, "messages_lifetime")
        keys_data.append({
            "key": key, "tier": tier, "tier_name": ti["name"], "status": status,
            "created_at": lic.get("created_at", 0),
            "created_at_human": ts_human(lic.get("created_at")),
            "expires_at": exp, "expires_at_human": ts_human(exp),
            "machines": lic.get("machines", []),
            "machine_count": len(lic.get("machines", [])),
            "max_machines": lic.get("max_machines_override") or ti["max_machines"],
            "max_profiles": ti.get("max_profiles", 1),
            "last_validated": lic.get("last_validated"),
            "notes": lic.get("notes", ""),
            "dms_used_month":     dms_used_month,
            "dm_limit_monthly":   dm_limit_monthly,
            "dms_used_lifetime":  dms_lifetime,
            # NEW admin-controlled quotas
            "leads_used":            leads_used,
            "leads_limit":           leads_limit,
            "coldnerd_pro_chars_used":  cn_pro_used,
            "coldnerd_pro_chars_limit": cn_pro_limit,
            # NEW lifetime activity counters
            "scrapes_lifetime":     scrapes_lt,
            "ai_scrapes_lifetime":  ai_scrapes_lt,
            "messages_lifetime":    messages_lt,
        })

    keys_data.sort(key=lambda x: x["created_at"], reverse=True)
    return cors({"success": True, "keys": keys_data})


@app.route("/api/admin/stats", methods=["GET", "OPTIONS"])
def admin_stats():
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    try:
        r = get_redis()
        all_keys = r.smembers("all_license_keys")
        s = {
            "total_keys": 0, "active": 0, "expired": 0, "revoked": 0,
            "trial": 0, "basic": 0, "pro": 0, "agency": 0,
            "total_machines": 0, "monthly_revenue": 0,
        }
        if all_keys:
            s["total_keys"] = len(all_keys)
            for key in all_keys:
                lic = get_lic(r, key)
                if not lic:
                    continue
                tier = lic.get("tier", "basic")
                s[tier] = s.get(tier, 0) + 1
                s["total_machines"] += len(lic.get("machines", []))
                if lic.get("revoked"):
                    s["revoked"] += 1
                elif time.time() > lic.get("expires_at", 0):
                    s["expired"] += 1
                else:
                    s["active"] += 1
                    s["monthly_revenue"] += TIERS.get(tier, {}).get("price", 0)

        # TTS stats
        tts_users = r.smembers("tts:all_users") or set()
        total_chars = 0
        total_requests = 0
        for tk in tts_users:
            u = _migrate_tts_usage(get_tts(r, tk) or {})
            if u:
                total_chars += u.get("chars_used", 0)
                total_requests += u.get("requests_count", 0)

        s["tts_active_users"] = len(tts_users)
        s["tts_total_chars"] = total_chars
        s["tts_total_requests"] = total_requests

        cfg = get_tts_config(r)
        s["tts_default_limit"] = cfg.get("default_char_limit", DEFAULT_CHAR_LIMIT)

        # Daily TTS data (last 30 days)
        daily = []
        for i in range(30):
            day_str = (datetime.now() - timedelta(days=29 - i)).strftime("%Y-%m-%d")
            day_raw = r.get(f"tts:daily:{day_str}")
            d = json.loads(day_raw) if isinstance(day_raw, str) else (day_raw or {"chars": 0, "requests": 0})
            daily.append({"date": day_str, "chars": d.get("chars", d.get("words", 0)), "requests": d.get("requests", 0)})
        s["tts_daily"] = daily

        # ── DM usage aggregates ────────────────────────────────────
        dms_total_lifetime = 0
        dms_total_month = 0
        if all_keys:
            month_bucket = datetime.now().strftime("%Y-%m")
            for key in all_keys:
                try:
                    life = r.get(f"usage:{key}:lifetime_dms")
                    if life: dms_total_lifetime += int(life)
                except Exception:
                    pass
                try:
                    mo = r.get(f"usage:{key}:dm_month:{month_bucket}")
                    if mo: dms_total_month += int(mo)
                except Exception:
                    pass
        s["dms_total_lifetime"] = dms_total_lifetime
        s["dms_total_month"]    = dms_total_month

        # Daily DM history (last 30 days, global)
        dms_daily = []
        for i in range(30):
            day_dt = datetime.now() - timedelta(days=29 - i)
            day_compact = day_dt.strftime("%Y%m%d")
            day_human   = day_dt.strftime("%Y-%m-%d")
            try:
                v = r.get(f"dms:daily:{day_compact}")
                count = int(v) if v else 0
            except Exception:
                count = 0
            dms_daily.append({"date": day_human, "dms": count})
        s["dms_daily"] = dms_daily

        # Daily scraping + message generation history (last 30 days)
        scrapes_daily = []
        for i in range(30):
            day_dt = datetime.now() - timedelta(days=29 - i)
            day_compact = day_dt.strftime("%Y%m%d")
            day_human   = day_dt.strftime("%Y-%m-%d")
            try:
                sc = r.get(f"scrapes:daily:{day_compact}")
                ai = r.get(f"ai_scrapes:daily:{day_compact}")
                mg = r.get(f"messages:daily:{day_compact}")
            except Exception:
                sc = ai = mg = 0
            scrapes_daily.append({
                "date": day_human,
                "scrapes": int(sc) if sc else 0,
                "ai_scrapes": int(ai) if ai else 0,
                "messages": int(mg) if mg else 0,
            })
        s["scrapes_daily"] = scrapes_daily

        # Lifetime totals across all keys
        total_scrapes = total_ai_scrapes = total_messages = 0
        if all_keys:
            for key in all_keys:
                total_scrapes    += _get_lifetime_counter(r, key, "scrapes_lifetime")
                total_ai_scrapes += _get_lifetime_counter(r, key, "ai_scrapes_lifetime")
                total_messages   += _get_lifetime_counter(r, key, "messages_lifetime")
        s["total_scrapes"]    = total_scrapes
        s["total_ai_scrapes"] = total_ai_scrapes
        s["total_messages"]   = total_messages

        return cors({"success": True, "stats": s})
    except Exception as e:
        return cors({"success": False, "error": f"Server error: {str(e)}"}, 500)


@app.route("/api/admin/revoke", methods=["POST", "OPTIONS"])
def admin_revoke():
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    d = request.get_json(silent=True) or {}
    key = d.get("key", "").strip()
    if not key:
        return cors({"success": False, "error": "Missing key"}, 400)
    r = get_redis()
    lic = get_lic(r, key)
    if not lic:
        return cors({"success": False, "error": "Key not found"})
    lic["revoked"] = True
    lic["revoked_at"] = time.time()
    save_lic(r, key, lic)
    return cors({"success": True, "message": "License revoked"})


@app.route("/api/admin/extend", methods=["POST", "OPTIONS"])
def admin_extend():
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    d = request.get_json(silent=True) or {}
    key = d.get("key", "").strip()
    days = int(d.get("days", 30))
    if not key:
        return cors({"success": False, "error": "Missing key"}, 400)
    r = get_redis()
    lic = get_lic(r, key)
    if not lic:
        return cors({"success": False, "error": "Key not found"})
    base = max(lic.get("expires_at", time.time()), time.time())
    lic["expires_at"] = base + (days * 86400)
    lic["revoked"] = False
    save_lic(r, key, lic)
    return cors({"success": True, "message": f"License extended by {days} days", "new_expires_at_human": ts_human(lic["expires_at"])})


@app.route("/api/admin/delete", methods=["POST", "OPTIONS"])
def admin_delete():
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    d = request.get_json(silent=True) or {}
    key = d.get("key", "").strip()
    if not key:
        return cors({"success": False, "error": "Missing key"}, 400)
    r = get_redis()
    r.delete(f"license:{key}")
    r.srem("all_license_keys", key)
    return cors({"success": True, "message": "License deleted permanently"})


@app.route("/api/admin/deactivate", methods=["POST", "OPTIONS"])
def admin_deactivate_machine():
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    d = request.get_json(silent=True) or {}
    key = d.get("key", "").strip()
    hwid = d.get("hwid", "").strip()
    if not key or not hwid:
        return cors({"success": False, "error": "Missing key or hwid"}, 400)
    r = get_redis()
    lic = get_lic(r, key)
    if not lic:
        return cors({"success": False, "error": "Key not found"})
    lic["machines"] = [m for m in lic.get("machines", []) if m["hwid"] != hwid]
    save_lic(r, key, lic)
    return cors({"success": True, "message": "Machine deactivated"})


# ==================== ADMIN TTS ENDPOINTS ====================

@app.route("/api/admin/tts/users", methods=["GET", "OPTIONS"])
def admin_tts_users():
    """List all TTS users with their character usage."""
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)

    r = get_redis()
    tts_keys = r.smembers("tts:all_users") or set()
    users = []
    for tk in tts_keys:
        u = _migrate_tts_usage(get_tts(r, tk) or {})
        if not u:
            continue
        lic = get_lic(r, tk)
        tier = lic.get("tier", "unknown") if lic else "unknown"
        tier_name = TIERS.get(tier, {}).get("name", "Unknown") if lic else "Unknown"
        cl = u.get("chars_limit", DEFAULT_CHAR_LIMIT)
        cu = u.get("chars_used", 0)
        users.append({
            "license_key": tk,
            "name": u.get("name", ""),
            "tier": tier, "tier_name": tier_name,
            "chars_used": cu, "chars_limit": cl,
            "chars_remaining": cl - cu,
            "usage_percent": round((cu / cl * 100) if cl > 0 else 0, 1),
            "requests_count": u.get("requests_count", 0),
            "last_request": ts_human(u.get("last_request")),
            "created_at": ts_human(u.get("created_at")),
        })

    users.sort(key=lambda x: x["chars_used"], reverse=True)
    return cors({"success": True, "users": users})


@app.route("/api/admin/tts/set-limit", methods=["POST", "OPTIONS"])
def admin_tts_set_limit():
    """Set character limit for a specific license key."""
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    d = request.get_json(silent=True) or {}
    key = d.get("key", "").strip()
    limit = int(d.get("limit", 0))
    if not key or limit <= 0:
        return cors({"success": False, "error": "Missing key or invalid limit"}, 400)

    r = get_redis()
    cfg = get_tts_config(r)
    usage = _migrate_tts_usage(get_tts(r, key) or {
        "chars_used": 0, "chars_limit": cfg["default_char_limit"],
        "requests_count": 0, "last_request": 0, "created_at": time.time(),
    })
    usage["chars_limit"] = limit
    save_tts(r, key, usage)
    r.sadd("tts:all_users", key)
    return cors({"success": True, "message": f"Character limit set to {limit:,}"})


@app.route("/api/admin/tts/add-chars", methods=["POST", "OPTIONS"])
def admin_tts_add_chars():
    """Add more characters to a user's limit."""
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    d = request.get_json(silent=True) or {}
    key = d.get("key", "").strip()
    chars = int(d.get("chars", d.get("words", 0)))
    if not key or chars <= 0:
        return cors({"success": False, "error": "Missing key or invalid character count"}, 400)

    r = get_redis()
    cfg = get_tts_config(r)
    usage = _migrate_tts_usage(get_tts(r, key) or {
        "chars_used": 0, "chars_limit": cfg["default_char_limit"],
        "requests_count": 0, "last_request": 0, "created_at": time.time(),
    })
    usage["chars_limit"] += chars
    save_tts(r, key, usage)
    r.sadd("tts:all_users", key)
    return cors({"success": True, "message": f"Added {chars:,} characters. New limit: {usage['chars_limit']:,}"})


@app.route("/api/admin/tts/reset", methods=["POST", "OPTIONS"])
def admin_tts_reset():
    """Reset character count for a user."""
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    d = request.get_json(silent=True) or {}
    key = d.get("key", "").strip()
    if not key:
        return cors({"success": False, "error": "Missing key"}, 400)

    r = get_redis()
    usage = _migrate_tts_usage(get_tts(r, key) or {})
    if not usage:
        return cors({"success": False, "error": "TTS user not found"})
    usage["chars_used"] = 0
    usage["requests_count"] = 0
    save_tts(r, key, usage)
    return cors({"success": True, "message": "Character count reset to 0"})


@app.route("/api/admin/tts/remove", methods=["POST", "OPTIONS"])
def admin_tts_remove():
    """Remove a TTS user's tracking data."""
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    d = request.get_json(silent=True) or {}
    key = d.get("key", "").strip()
    if not key:
        return cors({"success": False, "error": "Missing key"}, 400)

    r = get_redis()
    r.delete(f"tts:{key}")
    r.srem("tts:all_users", key)
    return cors({"success": True, "message": "TTS user removed"})


# ==================== EMAIL HELPER ====================

def send_license_email(to_email, license_key, tier_name, buyer_name=""):
    """Send license key email via Resend API."""
    if not RESEND_API_KEY:
        print(f"[EMAIL] RESEND_API_KEY not set. Key={license_key} for {to_email}")
        return {"sent": False, "error": "RESEND_API_KEY not set"}

    html_content = f"""
    <div style="font-family: 'Inter', Arial, sans-serif; max-width: 600px; margin: 0 auto; padding: 40px 20px;">
        <div style="text-align: center; margin-bottom: 30px;">
            <h1 style="color: #0d0d0d; font-size: 28px; margin: 0;">
                <span style="font-weight: 800;">Cold</span><span style="font-weight: 400;">Nerd</span>
            </h1>
        </div>
        <div style="background: linear-gradient(135deg, #2a6ff3 0%, #1f5ccf 100%); border-radius: 16px; padding: 32px; color: white; text-align: center; margin-bottom: 24px;">
            <h2 style="margin: 0 0 8px 0; font-size: 22px;">Your License Key</h2>
            <p style="margin: 0 0 20px 0; opacity: 0.8; font-size: 14px;">Thank you for your purchase{f', {buyer_name}' if buyer_name else ''}!</p>
            <div style="background: rgba(255,255,255,0.15); border-radius: 12px; padding: 16px; font-family: monospace; font-size: 20px; letter-spacing: 2px; font-weight: bold;">
                {license_key}
            </div>
        </div>
        <div style="background: #f8f9fa; border-radius: 12px; padding: 24px; margin-bottom: 24px;">
            <h3 style="margin: 0 0 12px 0; color: #0d0d0d; font-size: 16px;">Plan: {tier_name}</h3>
            <p style="margin: 0; color: #666; font-size: 14px; line-height: 1.6;">
                Open the ColdNerd desktop app, go to <b>Settings → License</b>, and paste your key to activate.
            </p>
        </div>
        <p style="text-align: center; color: #999; font-size: 12px;">
            Need help? Contact us at coldnerdai@gmail.com
        </p>
    </div>
    """

    try:
        resp = http_requests.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {RESEND_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "from": "ColdNerd <noreply@coldnerd.com>",
                "to": [to_email],
                "subject": f"Your ColdNerd {tier_name} License Key",
                "html": html_content,
            },
            timeout=15,
        )
        if resp.status_code in (200, 201):
            print(f"[EMAIL] Sent license key to {to_email}")
            return {"sent": True, "error": None}
        else:
            err = f"{resp.status_code} — {resp.text[:300]}"
            print(f"[EMAIL] Failed: {err}")
            return {"sent": False, "error": err}
    except Exception as e:
        print(f"[EMAIL] Error: {str(e)}")
        return {"sent": False, "error": str(e)}


# ==================== WHOP WEBHOOK ====================

def map_whop_to_tier(product_title="", amount=0):
    """Map Whop product title / payment amount to license tier.

    Plans (configured on whop.com/coldnerd):
      • Starter      — $27/mo  (yearly: ~$22/mo)   → max 6 profiles
      • Growth       — $67/mo  (yearly: ~$54/mo)   → max 15 profiles
      • Agency Pro   — $197/mo (yearly: ~$158/mo)  → unlimited + voice notes

    Amount is in cents. Yearly is 12× monthly with 20% off, so we also
    accept the matching yearly totals.
    """
    title_lower = (product_title or "").lower()

    # ── Title-based mapping (most reliable) ─────────────────────────
    if "agency" in title_lower:
        return "agency_pro"
    if "growth" in title_lower:
        return "growth"
    if "starter" in title_lower or "basic" in title_lower:
        return "starter"

    # ── Amount-based fallback (cents) ───────────────────────────────
    # Approx yearly totals: Starter $259, Growth $643, Agency $1891
    if amount >= 15000:    # >= $150 → Agency Pro (covers monthly $197 + yearly)
        return "agency_pro"
    if amount >= 5000:     # >= $50  → Growth
        return "growth"
    if amount >= 2000:     # >= $20  → Starter
        return "starter"

    # Default fallback
    return "starter"


@app.route("/api/debug/email-check", methods=["GET", "OPTIONS"])
def debug_email_check():
    """Temporary debug — check if RESEND_API_KEY is loaded."""
    if request.method == "OPTIONS":
        return cors({"ok": True})
    has_key = bool(RESEND_API_KEY)
    key_prefix = RESEND_API_KEY[:8] + "..." if has_key else "(empty)"
    return cors({"resend_key_loaded": has_key, "key_prefix": key_prefix})


@app.route("/api/webhooks/whop", methods=["POST", "OPTIONS"])
def whop_webhook():
    """Handle Whop webhook events (membership_activated, payment_created)."""
    if request.method == "OPTIONS":
        return cors({"ok": True})

    try:
        body = request.get_json(silent=True)
        if not body:
            return cors({"error": "Invalid JSON"}, 400)

        event_type = body.get("type", "")
        webhook_id = body.get("id", "")
        data = body.get("data", {})

        # Extract user info
        user_info = data.get("user", {})
        email = user_info.get("email", "")
        buyer_name = user_info.get("name", "")

        # Extract product info
        product = data.get("product", {})
        product_title = product.get("title", "")

        # Get payment amount if available (in dollars from Whop)
        amount = 0
        total = data.get("total")
        if total is not None:
            amount = int(float(total) * 100)  # Convert to cents

        print(f"[WHOP] type={event_type} email={email} product={product_title} amount={amount} wh_id={webhook_id}")

        r = get_redis()

        # Deduplicate: skip if already processed this webhook ID
        if webhook_id:
            if r.get(f"webhook_processed:{webhook_id}"):
                print(f"[WHOP] Already processed webhook {webhook_id}")
                return cors({"received": True, "action": "already_processed"})

        if not email:
            print("[WHOP] No email found in webhook data")
            return cors({"error": "No email in webhook data"}, 400)

        # Map to tier
        tier = map_whop_to_tier(product_title, amount)
        ti = TIERS.get(tier, TIERS["starter"])

        # Detect annual billing — Whop may pass plan/billing_period or
        # the amount itself will be ~12× the monthly price (with 20% off).
        plan = data.get("plan", {}) if isinstance(data.get("plan"), dict) else {}
        billing_period = (
            plan.get("billing_period")
            or plan.get("renewal_period")
            or data.get("billing_period")
            or data.get("plan_type")
            or ""
        )
        is_annual = False
        bp = str(billing_period).lower()
        if "year" in bp or "annual" in bp or bp in ("365", "12"):
            is_annual = True
        else:
            # Amount-based fallback per tier (cents)
            monthly_cents = {"starter": 2700, "growth": 6700, "agency_pro": 19700}.get(tier, 0)
            if monthly_cents and amount >= monthly_cents * 6:
                is_annual = True

        duration_days = 365 if is_annual else ti["duration_days"]

        # Generate license key
        key = generate_key()
        expires_at = time.time() + (duration_days * 86400)

        lic = {
            "key": key,
            "tier": tier,
            "created_at": time.time(),
            "expires_at": expires_at,
            "revoked": False,
            "machines": [],
            "max_machines_override": None,
            "last_validated": None,
            "notes": f"Whop auto — {email} — {product_title}",
        }

        save_lic(r, key, lic)
        r.sadd("all_license_keys", key)

        # Mark webhook as processed
        if webhook_id:
            r.set(f"webhook_processed:{webhook_id}", "1")

        print(f"[WHOP] Generated key={key} tier={tier} for {email}")

        # Send email with license key
        email_result = send_license_email(email, key, ti["name"], buyer_name)

        return cors({
            "success": True,
            "license_key": key,
            "tier": tier,
            "email_sent": email_result.get("sent", False) if isinstance(email_result, dict) else bool(email_result),
            "email_error": email_result.get("error") if isinstance(email_result, dict) else None,
        })

    except Exception as e:
        print(f"[WHOP] Error: {str(e)}")
        return cors({"error": f"Webhook processing failed: {str(e)}"}, 500)


@app.route("/api/admin/tts/set-name", methods=["POST", "OPTIONS"])
def admin_tts_set_name():
    """Set a display name for a TTS user (for admin identification)."""
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    d = request.get_json(silent=True) or {}
    key = d.get("key", "").strip()
    name = d.get("name", "").strip()
    if not key:
        return cors({"success": False, "error": "Missing key"}, 400)

    r = get_redis()
    cfg = get_tts_config(r)
    usage = _migrate_tts_usage(get_tts(r, key) or {
        "chars_used": 0, "chars_limit": cfg["default_char_limit"],
        "requests_count": 0, "last_request": 0, "created_at": time.time(),
    })
    usage["name"] = name
    save_tts(r, key, usage)
    r.sadd("tts:all_users", key)
    return cors({"success": True, "message": f"Name set to '{name}'" if name else "Name cleared"})


# ==================== ADMIN LEAD-SCRAPING ENDPOINTS ====================

@app.route("/api/admin/leads/list", methods=["GET", "OPTIONS"])
def admin_leads_list():
    """List every license that has lead-scraping usage tracked."""
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    r = get_redis()
    keys = r.smembers("leads:all_users") or set()
    rows = []
    for k in keys:
        rec = get_leads(r, k) or {}
        lic = get_lic(r, k)
        tier = lic.get("tier", "unknown") if lic else "unknown"
        ll = int(rec.get("leads_limit", DEFAULT_LEAD_LIMIT))
        lu = int(rec.get("leads_used", 0))
        rows.append({
            "license_key": k,
            "tier": tier,
            "leads_used": lu,
            "leads_limit": ll,
            "leads_remaining": max(0, ll - lu),
            "usage_percent": round((lu / ll * 100) if ll > 0 else 0, 1),
            "last_recorded": ts_human(rec.get("last_recorded")),
        })
    rows.sort(key=lambda x: x["leads_used"], reverse=True)
    return cors({"success": True, "users": rows})


@app.route("/api/admin/leads/set-limit", methods=["POST", "OPTIONS"])
def admin_leads_set_limit():
    """Set the lead-scraping cap for a specific license key."""
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    d = request.get_json(silent=True) or {}
    key = d.get("key", "").strip()
    limit = int(d.get("limit", 0))
    if not key or limit <= 0:
        return cors({"success": False, "error": "Missing key or invalid limit"}, 400)
    r = get_redis()
    rec = get_leads_or_default(r, key)
    rec["leads_limit"] = limit
    save_leads(r, key, rec)
    r.sadd("leads:all_users", key)
    return cors({"success": True, "message": f"Lead limit set to {limit:,}"})


@app.route("/api/admin/leads/add", methods=["POST", "OPTIONS"])
def admin_leads_add():
    """Add more leads to the license's cap (top-up)."""
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    d = request.get_json(silent=True) or {}
    key = d.get("key", "").strip()
    leads = int(d.get("leads", 0))
    if not key or leads <= 0:
        return cors({"success": False, "error": "Missing key or invalid lead count"}, 400)
    r = get_redis()
    rec = get_leads_or_default(r, key)
    rec["leads_limit"] = int(rec.get("leads_limit", DEFAULT_LEAD_LIMIT)) + leads
    save_leads(r, key, rec)
    r.sadd("leads:all_users", key)
    return cors({"success": True, "message": f"Added {leads:,} leads. New limit: {rec['leads_limit']:,}"})


@app.route("/api/admin/leads/reset", methods=["POST", "OPTIONS"])
def admin_leads_reset():
    """Reset the consumed-leads counter to zero (keeps the limit)."""
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    d = request.get_json(silent=True) or {}
    key = d.get("key", "").strip()
    if not key:
        return cors({"success": False, "error": "Missing key"}, 400)
    r = get_redis()
    rec = get_leads_or_default(r, key)
    rec["leads_used"] = 0
    save_leads(r, key, rec)
    return cors({"success": True, "message": "Lead counter reset to 0"})


@app.route("/api/admin/leads/default-limit", methods=["POST", "OPTIONS"])
def admin_leads_default_limit():
    """Change the default lead cap newly tracked licenses inherit."""
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    d = request.get_json(silent=True) or {}
    limit = int(d.get("limit", 0))
    if limit <= 0:
        return cors({"success": False, "error": "Invalid limit"}, 400)
    r = get_redis()
    cfg = json.loads(r.get("leads:config") or "{}") if r.get("leads:config") else {}
    cfg["default_lead_limit"] = limit
    r.set("leads:config", json.dumps(cfg))
    return cors({"success": True, "message": f"Default lead limit set to {limit:,}"})


@app.route("/api/admin/tts/default-limit", methods=["POST", "OPTIONS"])
def admin_tts_default_limit():
    """Set the global default character limit for new users."""
    if not verify_admin(request):
        return cors({"success": False, "error": "Unauthorized"}, 401)
    d = request.get_json(silent=True) or {}
    limit = int(d.get("limit", 0))
    if limit <= 0:
        return cors({"success": False, "error": "Invalid limit"}, 400)

    r = get_redis()
    cfg = get_tts_config(r)
    cfg["default_char_limit"] = limit
    cfg.pop("default_word_limit", None)
    r.set("tts:config", json.dumps(cfg))
    return cors({"success": True, "message": f"Default character limit set to {limit:,}"})


# ==================== UTILITY ====================

@app.route("/api/health", methods=["GET", "OPTIONS"])
def health():
    return cors({"status": "ok", "service": "ColdNerd License Server", "timestamp": time.time()})


@app.route("/api/debug", methods=["GET", "OPTIONS"])
def debug_env():
    url = os.environ.get("UPSTASH_REDIS_REST_URL", "")
    token = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
    result = {
        "has_redis_url": bool(url),
        "redis_url_prefix": url[:30] + "..." if len(url) > 30 else url,
        "has_redis_token": bool(token), "token_length": len(token),
        "has_admin_pw": bool(os.environ.get("ADMIN_PASSWORD", "")),
        "has_hume_key": bool(HUME_API_KEY),
    }
    try:
        r = get_redis()
        r.ping()
        result["redis_connected"] = True
    except Exception as e:
        result["redis_connected"] = False
        result["redis_error"] = str(e)
    return cors(result)


# ==================== DASHBOARD ====================

DASHBOARD_HTML = None
FAVICON_DATA = None

def _load_dashboard():
    global DASHBOARD_HTML
    # Always reload to avoid stale cache on Vercel
    for d in [
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "public", "index.html"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "public", "index.html"),
        "/var/task/public/index.html",
    ]:
        if os.path.exists(d):
            with open(d, "r", encoding="utf-8") as f:
                DASHBOARD_HTML = f.read()
            return DASHBOARD_HTML
    return DASHBOARD_HTML  # return cached if file not found


def _load_favicon():
    global FAVICON_DATA
    if FAVICON_DATA:
        return FAVICON_DATA
    for d in [
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "public", "favicon.png"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "public", "favicon.png"),
        "/var/task/public/favicon.png",
    ]:
        if os.path.exists(d):
            with open(d, "rb") as f:
                FAVICON_DATA = f.read()
            return FAVICON_DATA
    # Fallback: fetch from GitHub
    try:
        gh = http_requests.get("https://raw.githubusercontent.com/Ahmed-DEVArea/ColdnerdServer/main/public/favicon.png", timeout=10)
        if gh.status_code == 200:
            FAVICON_DATA = gh.content
            return FAVICON_DATA
    except Exception:
        pass
    return None


@app.route("/favicon.ico", methods=["GET"])
@app.route("/favicon.png", methods=["GET"])
def serve_favicon():
    data = _load_favicon()
    if data:
        resp = make_response(data)
        resp.headers["Content-Type"] = "image/png"
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp
    return "", 404


@app.route("/api/contact", methods=["POST", "OPTIONS"])
def contact_form():
    """Handle contact form submissions — sends email to coldnerdai@gmail.com via Resend."""
    if request.method == "OPTIONS":
        return cors({"ok": True})

    d = request.get_json(silent=True)
    if not d:
        return cors({"success": False, "error": "Invalid JSON"}, 400)

    name = (d.get("name") or "").strip()
    email = (d.get("email") or "").strip()
    queries = (d.get("queries") or "").strip()

    if not name or not email or not queries:
        return cors({"success": False, "error": "Missing required fields"}, 400)

    if not RESEND_API_KEY:
        return cors({"success": False, "error": "Email service not configured"}, 503)

    html_body = f"""
    <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; padding: 24px;">
        <h2 style="color: #2a6ff3; margin-bottom: 20px;">New Contact Form Submission</h2>
        <table style="width: 100%; border-collapse: collapse;">
            <tr>
                <td style="padding: 10px 0; font-weight: bold; color: #333; width: 100px;">Name:</td>
                <td style="padding: 10px 0; color: #555;">{name}</td>
            </tr>
            <tr style="border-top: 1px solid #eee;">
                <td style="padding: 10px 0; font-weight: bold; color: #333;">Email:</td>
                <td style="padding: 10px 0; color: #555;"><a href="mailto:{email}">{email}</a></td>
            </tr>
            <tr style="border-top: 1px solid #eee;">
                <td style="padding: 10px 0; font-weight: bold; color: #333; vertical-align: top;">Query:</td>
                <td style="padding: 10px 0; color: #555; white-space: pre-wrap;">{queries}</td>
            </tr>
        </table>
    </div>
    """

    try:
        resp = http_requests.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {RESEND_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "from": "ColdNerd Contact <onboarding@resend.dev>",
                "to": ["coldnerdai@gmail.com"],
                "reply_to": email,
                "subject": f"Contact: {name}",
                "html": html_body,
            },
            timeout=15,
        )
        if resp.status_code in (200, 201):
            return cors({"success": True})
        else:
            print(f"[CONTACT] Resend error: {resp.status_code} — {resp.text[:200]}")
            return cors({"success": False, "error": "Failed to send email"}, 500)
    except Exception as e:
        print(f"[CONTACT] Error: {str(e)}")
        return cors({"success": False, "error": "Email service error"}, 500)


@app.route("/portal", methods=["GET"])
def serve_portal():
    """Customer portal (public/portal.html)."""
    base = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(os.path.dirname(base), "public", "portal.html"),
              os.path.join(base, "..", "public", "portal.html"),
              "/var/task/public/portal.html"):
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                resp = make_response(f.read())
            resp.headers["Content-Type"] = "text/html; charset=utf-8"
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            return resp
    # Same fallback as the admin dashboard: the file is not always bundled.
    try:
        gh = http_requests.get("https://raw.githubusercontent.com/Ahmed-DEVArea/ColdnerdServer/main/public/portal.html", timeout=10)
        if gh.status_code == 200:
            resp = make_response(gh.text)
            resp.headers["Content-Type"] = "text/html; charset=utf-8"
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            return resp
    except Exception:
        pass
    return "Portal could not be loaded", 500


@app.route("/", methods=["GET"])
def serve_dashboard():
    html = _load_dashboard()
    if html:
        resp = make_response(html)
        resp.headers["Content-Type"] = "text/html; charset=utf-8"
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return resp
    # Fallback: fetch from GitHub raw
    try:
        gh = http_requests.get("https://raw.githubusercontent.com/Ahmed-DEVArea/ColdnerdServer/main/public/index.html", timeout=10)
        if gh.status_code == 200:
            DASHBOARD_HTML = gh.text
            resp = make_response(DASHBOARD_HTML)
            resp.headers["Content-Type"] = "text/html; charset=utf-8"
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            return resp
    except Exception:
        pass
    return "Dashboard could not be loaded", 500
