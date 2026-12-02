"""Umumiy konfiguratsiya, .env va kontakt/kanal yordamchi funksiyalari."""

import json
import os
import re
from copy import deepcopy
from datetime import datetime, timedelta, timezone

UZ_TZ = timezone(timedelta(hours=5))

INVITE_LINK_RE = re.compile(
    r"^(?:https?://)?(?:t\.me|telegram\.me)/(?:\+|joinchat/)([A-Za-z0-9_-]+)/?$",
    re.IGNORECASE,
)
USERNAME_LINK_RE = re.compile(
    r"^(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,})/?$",
    re.IGNORECASE,
)


def load_dotenv_file(env_path: str, override: bool = False) -> None:
    """Lokal .env faylini standart kutubxona yordamida os.environ ga yuklaydi."""
    if not env_path or not os.path.exists(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if (val.startswith('"') and val.endswith('"')) or (
                val.startswith("'") and val.endswith("'")
            ):
                val = val[1:-1]
            if override or key not in os.environ or not os.environ[key].strip():
                os.environ[key] = val


def upsert_env_var(env_path: str, key: str, value: str) -> None:
    """Lokal .env faylida kalitni qo'shadi yoki yangilaydi."""
    lines = []
    found = False
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            for raw_line in f:
                stripped = raw_line.strip()
                if stripped and not stripped.startswith("#") and "=" in stripped:
                    k, _ = stripped.split("=", 1)
                    if k.strip() == key:
                        lines.append(f"{key}={value}\n")
                        found = True
                        continue
                lines.append(raw_line if raw_line.endswith("\n") else raw_line + "\n")
    if not found:
        lines.append(f"{key}={value}\n")
    with open(env_path, "w", encoding="utf-8") as f:
        f.writelines(lines)
    try:
        os.chmod(env_path, 0o600)
    except OSError:
        pass


def extract_invite_hash(target):
    """Telegram yopiq taklif havolasidan invite hashni ajratib oladi."""
    if not isinstance(target, str):
        return None
    m = INVITE_LINK_RE.match(target.strip())
    return m.group(1) if m else None


def parse_target_ref(raw_target):
    """Kanal ID, @username yoki Telegram havolasini normalizatsiya qiladi."""
    if raw_target is None:
        return None
    if isinstance(raw_target, int):
        return raw_target
    text = str(raw_target).strip()
    if not text:
        return None
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if extract_invite_hash(text):
        return text
    m_user = USERNAME_LINK_RE.match(text)
    if m_user:
        return f"@{m_user.group(1)}"
    return text


def normalize_username(username: str) -> str:
    """Telegram username ni taqqoslash uchun standart ko'rinishga keltiradi."""
    return (username or "").strip().lstrip("@").lower()


def matches_allowed_entry(entry: dict, user_id=None, username=None) -> bool:
    """Kontakt yoki bot yozuvi ID yoki username bo'yicha mos kelishini tekshiradi."""
    if user_id is not None and entry.get("id") == user_id:
        return True
    norm_target = normalize_username(username)
    norm_entry = normalize_username(entry.get("username"))
    return bool(norm_target and norm_entry and norm_target == norm_entry)


def find_allowed_entry(entries, user_id=None, username=None):
    """Ro'yxatdan ID yoki username bo'yicha birinchi mos yozuvni topadi."""
    for entry in entries or []:
        if matches_allowed_entry(entry, user_id=user_id, username=username):
            return entry
    return None


def today_uz_str(now_dt: datetime = None) -> str:
    """O'zbekiston vaqti (UTC+5) bo'yicha bugungi sana satrini qaytaradi."""
    dt = now_dt.astimezone(UZ_TZ) if now_dt else datetime.now(UZ_TZ)
    return dt.strftime("%Y-%m-%d")


def empty_stat_bucket() -> dict:
    """Bitta statistika davri uchun bo'sh hisoblagich yaratadi."""
    return {
        "videos": 0,
        "photos": 0,
        "krujoks": 0,
        "view_once": 0,
        "bytes": 0,
        "errors": 0,
    }


def format_bytes(num_bytes: int) -> str:
    """Bayt hajmini o'qilishi qulay KB/MB/GB ko'rinishiga o'giradi."""
    size = float(max(num_bytes or 0, 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return "0 B"


def _normalize_stats_dict(raw_stats) -> dict:
    today = today_uz_str()
    base = {
        "today_date": today,
        "today": empty_stat_bucket(),
        "total": empty_stat_bucket(),
        "by_source": {},
        "last_speed_mbps": 0.0,
    }
    if not isinstance(raw_stats, dict):
        return base

    base["today_date"] = raw_stats.get("today_date") or today
    for scope in ("today", "total"):
        if isinstance(raw_stats.get(scope), dict):
            for k in base[scope]:
                base[scope][k] = int(raw_stats[scope].get(k, 0) or 0)

    if base["today_date"] != today:
        base["today_date"] = today
        base["today"] = empty_stat_bucket()

    if isinstance(raw_stats.get("by_source"), dict):
        for src_name, item in raw_stats["by_source"].items():
            if isinstance(item, dict):
                base["by_source"][str(src_name)] = {
                    "count": int(item.get("count", 0) or 0),
                    "bytes": int(item.get("bytes", 0) or 0),
                }

    try:
        base["last_speed_mbps"] = float(raw_stats.get("last_speed_mbps", 0.0) or 0.0)
    except (TypeError, ValueError):
        base["last_speed_mbps"] = 0.0
    return base


def record_transfer_stat(
    cfg: dict,
    source_name: str,
    media_kind: str,
    byte_size: int = 0,
    is_view_once: bool = False,
    speed_mbps: float = None,
    is_error: bool = False,
    now_dt: datetime = None,
) -> dict:
    """Uzatish natijasini kunlik va umumiy statistikaga qo'shadi."""
    stats = _normalize_stats_dict(cfg.get("stats"))
    today = today_uz_str(now_dt)
    if stats["today_date"] != today:
        stats["today_date"] = today
        stats["today"] = empty_stat_bucket()

    if is_error:
        stats["today"]["errors"] += 1
        stats["total"]["errors"] += 1
    else:
        field = {
            "video": "videos",
            "photo": "photos",
            "krujok": "krujoks",
        }.get(media_kind, "videos")

        size_val = max(int(byte_size or 0), 0)
        for scope in ("today", "total"):
            stats[scope][field] += 1
            stats[scope]["bytes"] += size_val
            if is_view_once:
                stats[scope]["view_once"] += 1

        src_key = (source_name or "Noma'lum").strip()[:48] or "Noma'lum"
        src_entry = stats["by_source"].setdefault(src_key, {"count": 0, "bytes": 0})
        src_entry["count"] += 1
        src_entry["bytes"] += size_val

        # Env var ixcham qolishi uchun faqat top 20 ta manbani saqlaymiz
        if len(stats["by_source"]) > 20:
            top_items = sorted(
                stats["by_source"].items(),
                key=lambda kv: (kv[1]["count"], kv[1]["bytes"]),
                reverse=True,
            )[:20]
            stats["by_source"] = dict(top_items)

        if speed_mbps is not None and speed_mbps > 0:
            stats["last_speed_mbps"] = round(float(speed_mbps), 1)

    cfg["stats"] = stats
    return stats


def default_config(channel_target=None) -> dict:
    """Boshlang'ich maxfiy ma'lumotlarsiz bo'sh konfiguratsiya yaratadi."""
    parsed = parse_target_ref(channel_target)
    return {
        "allowed_users": [],
        "auto_reply": False,
        "custom_persona": "",
        "album_settings": {
            "enabled": True,
            "channel_id": parsed if isinstance(parsed, int) else None,
            "channel_ref": parsed if not isinstance(parsed, int) else None,
            "allowed_users": [],
            "include_all_allowed": False,
        },
        "stats": _normalize_stats_dict(None),
    }


def _merge_env_contacts(cfg: dict, raw_env_json: str) -> dict:
    """ALLOWED_CONTACTS_JSON muhit o'zgaruvchisidan kontakt va statistikani birlashtiradi."""
    try:
        parsed = json.loads(raw_env_json)
    except Exception:
        return cfg

    if isinstance(parsed, dict):
        if "album_settings" in parsed and isinstance(parsed["album_settings"], dict):
            cfg["album_settings"].update(parsed["album_settings"])
        if isinstance(parsed.get("allowed_users"), list):
            cfg["allowed_users"] = parsed["allowed_users"]
        if isinstance(parsed.get("stats"), dict):
            cfg["stats"] = _normalize_stats_dict(parsed["stats"])
    elif isinstance(parsed, list):
        cfg["album_settings"]["allowed_users"] = parsed
    return cfg


_CONFIG_CACHE = {}


def clear_config_cache(config_file: str = None) -> None:
    """Konfiguratsiya keshini tozalaydi (testlar yoki qayta yuklash uchun)."""
    if config_file is None:
        _CONFIG_CACHE.clear()
    else:
        _CONFIG_CACHE.pop(os.path.abspath(config_file), None)


def load_config(config_file: str, default_target=None) -> dict:
    """Konfiguratsiyani xotira keshidan, fayldan yoki muhit o'zgaruvchisidan yuklaydi."""
    abs_path = os.path.abspath(config_file)
    cached = _CONFIG_CACHE.get(abs_path)
    if cached is not None:
        return cached

    base = default_config(default_target)
    if not os.path.exists(config_file):
        env_contacts = os.environ.get("ALLOWED_CONTACTS_JSON", "").strip()
        if env_contacts:
            base = _merge_env_contacts(base, env_contacts)
        save_config(config_file, base)
        return _CONFIG_CACHE[abs_path]

    try:
        with open(config_file, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        _CONFIG_CACHE[abs_path] = base
        return base

    merged = deepcopy(base)
    if isinstance(cfg, dict):
        merged.update({k: v for k, v in cfg.items() if k not in ("album_settings", "stats")})
        album_cfg = cfg.get("album_settings")
        if isinstance(album_cfg, dict):
            merged["album_settings"].update(album_cfg)
        if isinstance(cfg.get("stats"), dict):
            merged["stats"] = _normalize_stats_dict(cfg["stats"])

    env_target = parse_target_ref(default_target)
    if env_target is not None:
        if isinstance(env_target, int) and merged["album_settings"].get("channel_id") is None:
            merged["album_settings"]["channel_id"] = env_target
        elif not isinstance(env_target, int) and not merged["album_settings"].get("channel_ref"):
            merged["album_settings"]["channel_ref"] = env_target

    _CONFIG_CACHE[abs_path] = merged
    return merged


def save_config(config_file: str, cfg: dict) -> None:
    """Konfiguratsiyani JSON faylga va xotira keshiga saqlaydi."""
    abs_path = os.path.abspath(config_file)
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(config_file, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    _CONFIG_CACHE[abs_path] = cfg
