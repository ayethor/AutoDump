"""
AutoDump - плагин автодемпинга цен для FunPayCardinal.

Раз в несколько минут проверяет таблицы выбранных категорий FunPay и ставит
цены лотов на шаг ниже самого дешевого конкурента, не опускаясь ниже минимума.
Когда конкуренты поднимают цены, возвращает цену вверх до потолка.
Работает с категориями целиком и отдельными лотами. Управление: /autodump.
"""
from __future__ import annotations

import html as html_mod
import json
import logging
import os
import re
import tempfile
import threading
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any, Optional

from bs4 import BeautifulSoup
from telebot.types import (
    CallbackQuery,
    InlineKeyboardButton as B,
    InlineKeyboardMarkup as K,
    Message,
)

from tg_bot import CBT
from tg_bot.static_keyboards import CLEAR_STATE_BTN

if TYPE_CHECKING:
    from cardinal import Cardinal

NAME = "AutoDump"
VERSION = "1.3.0"
DESCRIPTION = "Автодемпинг цен ниже конкурентов. /autodump"
CREDITS = "AutoDump"
UUID = "b9df5992-e652-4f04-a1cb-298010fa325d"
SETTINGS_PAGE = True
BIND_TO_DELETE = None

logger = logging.getLogger("FPC.AutoDump")
_P = "ADMP"
_DIR = f"storage/plugins/{UUID}"
_CFG_PATH = f"{_DIR}/config.json"
_STATS_PATH = f"{_DIR}/stats.json"

_lock = threading.RLock()
_cycle_lock = threading.Lock()
_cardinal: Optional["Cardinal"] = None
STOP = threading.Event()
_worker_started = False
_loaded = False

# Файлы с ошибкой чтения, чтобы не затереть их при сохранении
_write_blocked: set[str] = set()
_missing_lots_notified: set[int] = set()
_cooldown_until: float = 0.0
# Отношение цены на витрине к цене в редакторе по подкатегориям
_commission_ratio: dict[int, float] = {}
_pending_lots: dict[int, list[int]] = {}

MAX_ON_PAGE = 8

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "test_mode": True,
    "interval_sec": 300,
    "default_step": 1.0,
    "default_min_price": 1.0,
    "max_changes_per_hour": 20,
    "max_drop_pct": 35.0,
    "calibrate_commission": True,
    "notify_changes": True,
    "notify_errors": True,
    "targets": [],
    "target_seq": 1,
}

STATS_DEFAULT: dict[str, Any] = {
    "changes": [],
    "price_history": {},
    "totals": {"dump": 0, "restore": 0, "test": 0, "errors": 0, "cycles": 0},
    "last_cycle": None,
}

SETTINGS: dict[str, Any] = dict(DEFAULTS)
STATS: dict[str, Any] = json.loads(json.dumps(STATS_DEFAULT))


# Хранилище

def _listdir(d: str) -> list[str]:
    try:
        return os.listdir(d)
    except OSError:
        return []


def _today() -> str:
    return time.strftime("%Y%m%d")


def _atomic_write(path: str, data: Any) -> bool:
    if path in _write_blocked:
        logger.warning(f"[{_P}] запись в {os.path.basename(path)} заблокирована после сбоя чтения")
        return False
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)

    bak = f"{path}.bak-{_today()}"
    try:
        os.stat(path)
        exists = True
    except OSError:
        exists = False
    if exists:
        try:
            os.stat(bak)
        except OSError:
            try:
                with open(path, "rb") as src, open(bak, "wb") as dst:
                    dst.write(src.read())
            except OSError:
                pass

    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return True
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _safe_read(path: str, default: dict) -> tuple[dict, bool]:
    """Читает JSON. При поломке файла берет бэкап и блокирует перезапись."""
    try:
        os.stat(path)
    except OSError:
        return json.loads(json.dumps(default)), True

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("root is not dict")
        _write_blocked.discard(path)
        return data, True
    except (json.JSONDecodeError, OSError, ValueError, UnicodeDecodeError, MemoryError) as err:
        logger.warning(f"[{_P}] сбой чтения {os.path.basename(path)}: {err}")
        _write_blocked.add(path)
        try:
            with open(path, "rb") as raw:
                corrupt = raw.read()
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(f"{path}.corrupt-{int(time.time())}", "wb") as out:
                out.write(corrupt)
        except OSError:
            pass

        base = os.path.basename(path) + ".bak-"
        baks = sorted(
            (name for name in _listdir(os.path.dirname(path) or ".") if name.startswith(base)),
            reverse=True,
        )
        for name in baks:
            bak_path = os.path.join(os.path.dirname(path) or ".", name)
            try:
                with open(bak_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    logger.warning(f"[{_P}] восстановлено из бэкапа {name}, запись на диск отключена")
                    return data, False
            except (json.JSONDecodeError, OSError, ValueError, MemoryError):
                continue

        return json.loads(json.dumps(default)), False


def _ensure_loaded() -> None:
    global SETTINGS, STATS, _loaded
    with _lock:
        if _loaded:
            return
        cfg_data, cfg_ok = _safe_read(_CFG_PATH, DEFAULTS)
        SETTINGS = {**DEFAULTS, **cfg_data}
        if not isinstance(SETTINGS.get("targets"), list):
            SETTINGS["targets"] = []

        st_data, _st_ok = _safe_read(_STATS_PATH, STATS_DEFAULT)
        STATS = {**json.loads(json.dumps(STATS_DEFAULT)), **st_data}
        if not isinstance(STATS.get("changes"), list):
            STATS["changes"] = []
        if not isinstance(STATS.get("price_history"), dict):
            STATS["price_history"] = {}
        totals = STATS.get("totals")
        if not isinstance(totals, dict):
            STATS["totals"] = json.loads(json.dumps(STATS_DEFAULT["totals"]))
        else:
            for k, v in STATS_DEFAULT["totals"].items():
                totals.setdefault(k, v)
        _loaded = True
        if not cfg_ok:
            _notify(
                "⚠️ <b>AutoDump</b>: конфиг поврежден и не прочитался. "
                "Загружен бэкап, запись на диск заблокирована до проверки файла."
            )


def _save_cfg() -> bool:
    with _lock:
        snap = json.loads(json.dumps(SETTINGS))
    return _atomic_write(_CFG_PATH, snap)


def _save_stats() -> bool:
    with _lock:
        if len(STATS["changes"]) > 200:
            STATS["changes"] = STATS["changes"][-200:]
        for lot_id, hist in list(STATS["price_history"].items()):
            if isinstance(hist, list) and len(hist) > 50:
                STATS["price_history"][lot_id] = hist[-50:]
        snap = json.loads(json.dumps(STATS))
    return _atomic_write(_STATS_PATH, snap)


# Утилиты

def _auth(user) -> bool:
    try:
        return int(user.id) in _cardinal.telegram.authorized_users
    except Exception:
        return False


def _esc(text: Any) -> str:
    return html_mod.escape(str(text if text is not None else ""))


def _plugin_enabled(c: "Cardinal") -> bool:
    pl = c.plugins.get(UUID)
    return bool(pl and pl.enabled)


def _is_active(c: "Cardinal") -> bool:
    return _plugin_enabled(c) and bool(SETTINGS.get("enabled", True))


def _notify(text: str, kb: K | None = None) -> None:
    """Шлет только авторизованным пользователям ПУ."""
    tg = _cardinal.telegram if _cardinal else None
    if not tg:
        return
    for uid in list(tg.authorized_users or []):
        try:
            tg.bot.send_message(
                int(uid),
                text,
                reply_markup=kb,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception as e:
            logger.warning(f"[{_P}] notify {uid}: {e}")


def _edit_msg(chat_id: int, msg_id: int, text: str, kb: K | None = None) -> None:
    bot = _cardinal.telegram.bot
    if len(text) > 4096:
        text = text[:4090] + "\n..."
    try:
        bot.edit_message_text(
            text, chat_id, msg_id,
            reply_markup=kb,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except Exception as e:
        s = str(e)
        if "message is not modified" in s:
            return
        if "message to edit not found" in s or "message can't be edited" in s:
            bot.send_message(
                chat_id, text, reply_markup=kb,
                parse_mode="HTML", disable_web_page_preview=True,
            )
            return
        raise


def _parse_num(text: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        t = str(text or "").replace("\xa0", "").replace(" ", "").replace(",", ".")
        v = float(t)
        if v != v:
            return default
        return v
    except (ValueError, TypeError, AttributeError):
        return default


def _parse_int_list(text: Any) -> list[int]:
    seen: list[int] = []
    for x in re.findall(r"\d+", str(text or "")):
        n = int(x)
        if n not in seen:
            seen.append(n)
    return seen


def _parse_str_list(text: Any) -> list[str]:
    parts = re.split(r"[,\n;]+", str(text or ""))
    return [p.strip() for p in parts if p.strip()]


def _round_price(p: float) -> float:
    return round(float(p), 4 if abs(p) < 1.0 else 2)


def _fmt_price(p: Optional[float]) -> str:
    if p is None:
        return "-"
    if abs(p) < 1.0:
        return f"{p:.4f}".rstrip("0").rstrip(".") or "0"
    if abs(p - round(p)) < 0.005:
        return f"{int(round(p))}"
    return f"{p:.2f}".rstrip("0").rstrip(".")


def _ts_str(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%d.%m %H:%M")


# Парсинг таблицы конкурентов FunPay (a.tc-item)
# Атрибуты строки задают фильтры витрины: data-f-type, data-f-region,
# data-f-quantity, data-f-method, data-auto, data-online

_NUM_CYR: dict[int, str] = {}


# Regex-парсер витрины: быстрее BeautifulSoup на страницах в 5 МБ,
# где у каждого из тысяч лотов своё поддерево.
_TC_ITEM_RE = re.compile(
    r'<a\s+[^>]*href="([^"]+)"[^>]*class="[^"]*tc-item([^"]*)"([^>]*)>(.*?)</a>',
    re.S | re.I,
)


def _strip_tags(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = s.replace("&nbsp;", " ").replace("&", "&").replace("<", "<").replace(">", ">")
    return " ".join(s.split())


def _parse_attr_str(attr_str: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in re.finditer(r'([\w-]+)\s*=\s*"([^"]*)"', attr_str or ""):
        out[m.group(1)] = m.group(2)
    return out


def _parse_competitors(page_html: str) -> list[dict]:
    out: list[dict] = []
    if not page_html:
        return out
    for m in _TC_ITEM_RE.finditer(page_html):
        href, cls_mid, attrs_str, block = m.group(1), m.group(2), m.group(3), m.group(4)
        attrs = _parse_attr_str(attrs_str)

        pm = re.search(r'class="tc-price"[^>]*data-s="([\d.]+)"', block)
        price: Optional[float] = None
        if pm:
            price = _parse_num(pm.group(1))
        if price is None:
            pm2 = re.search(r'class="tc-price"[^>]*>(.*?)</div>', block, re.S)
            if pm2:
                price = _parse_num(_strip_tags(pm2.group(1)))
        if price is None or price <= 0:
            continue

        sm = re.search(r'class="media-user-name"[^>]*>\s*([^<]+?)\s*</div>', block)
        seller = sm.group(1) if sm else ""

        seller_id: Optional[int] = None
        am = re.search(r'data-href="[^"]*?/users/(\d+)/', block)
        if am:
            seller_id = int(am.group(1))

        dm = re.search(r'class="tc-desc-text"[^>]*>(.*?)</div>', block, re.S)
        desc = _strip_tags(dm.group(1)) if dm else ""

        srv_m = re.search(r'class="tc-server(?:-inside)?"[^>]*>\s*([^<]+?)\s*</div>', block)
        server = srv_m.group(1) if srv_m else ""

        online = attrs.get("data-online") == "1" or "media-user online" in block
        auto = attrs.get("data-auto") == "1" or "auto-dlv-icon" in block

        oid = re.search(r"[?&]id=(\d+)", href)
        offer_id = int(oid.group(1)) if oid else 0

        f_attrs = {
            k[len("data-f-"):]: v for k, v in attrs.items() if k.startswith("data-f-")
        }
        out.append(
            {
                "price": price,
                "seller": seller,
                "seller_id": seller_id,
                "desc": desc,
                "server": server,
                "online": online,
                "auto": auto,
                "f": f_attrs,
                "offer_id": offer_id,
            }
        )
    return out


def _norm_text(s: str) -> str:
    t = (s or "").lower().replace("ё", "е")
    return " ".join(t.split())


def _extract_stars_qty(desc: str) -> Optional[float]:
    """Достает количество звезд из описания вида «100 звёзд» / «50 stars»."""
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:зв[её]зд|звезд|stars?)", desc or "", re.I)
    if m:
        try:
            return float(m.group(1).replace(",", "."))
        except ValueError:
            return None
    return None


def _parse_num_loose(text: Any, default: Optional[float] = None) -> Optional[float]:
    """Достает первое число из произвольного текста: «150 руб», «50 звёзд»."""
    m = re.search(r"-?\d+(?:[.,]\d+)?", str(text or "").replace("\xa0", " "))
    if not m:
        return default
    try:
        return float(m.group(0).replace(",", "."))
    except ValueError:
        return default


def _round_up100(v: float) -> float:
    """Округление вверх до сотых: пакет 50 звезд не покроется ценой за 13."""
    from math import ceil
    return ceil(v * 100.0) / 100.0


# ─── Проверка: вспомогательный разбор характеристик лота ──────

def _stars_qty_from_attrs(f_attrs: dict, desc: str) -> tuple[Optional[float], str]:
    """
    Достает количество звезд из атрибутов витрины и описания.
    Возвращает (количество, источник) или (None, "не указано").
    """
    raw = f_attrs.get("quantity") or ""
    d = desc or ""
    # «Другое количество» = продавец продает произвольный объем, нормализовать нельзя
    if "другое количество" in raw.lower() or "different amount" in raw.lower():
        return None, "«другое количество» в фильтре витрины"
    if "другое количество" in d.lower() or "different amount" in d.lower():
        return None, "«другое количество» в описании"
    if raw:
        q = _extract_stars_qty(raw)
        if q is not None:
            return q, "фильтр витрины"
        q = _parse_num(raw.split()[0] if raw.split() else "")
        if q is not None and q > 0:
            return q, "фильтр витрины"
    q = _extract_stars_qty(desc)
    if q is not None:
        return q, "описание лота"
    return None, "не указано"


def _stars_method(f_attrs: dict, desc: str) -> str:
    m = (f_attrs.get("method") or "").strip().lower()
    if m:
        return m
    d = (desc or "").lower()
    if "по username" in d or "by username" in d:
        return "по username"
    if "подарком" in d or "as a gift" in d:
        return "подарком"
    if "заход" in d or "logging" in d:
        return "с заходом на аккаунт"
    return ""


def _steam_deal_type(f_attrs: dict, desc: str) -> str:
    t = (f_attrs.get("type") or "").strip().lower()
    if t:
        return t
    d = (desc or "").lower()
    if "аренда" in d or "rent" in d:
        return "аренда"
    if "продажа" in d or "sale" in d or "аккаунт" in d:
        return "продажа"
    return ""


def _steam_region(f_attrs: dict, desc: str) -> str:
    r = (f_attrs.get("region") or "").strip().lower()
    if r:
        return r
    return ""


_STEAM_REGIONS = (
    "аргентина", "болгария", "венгрия", "вьетнам", "германия", "индонезия",
    "испания", "казахстан", "китай", "польша", "россия", "румыния",
    "словакия", "сша", "турция", "украина", "франция", "чехия", "эстония", "другой",
)


def _steam_region_from_desc(desc: str) -> str:
    d = (desc or "").lower()
    for r in _STEAM_REGIONS:
        if r in d:
            return r
    return ""


def _steam_level_from_desc(desc: str) -> Optional[float]:
    d = desc or ""
    m = re.search(r"(?:лвл|lvl|level|уровень)\D{0,5}(\d{1,3})", d, re.I)
    if m:
        return float(m.group(1))
    return None


def _steam_rent_days_from_desc(desc: str) -> Optional[float]:
    """Срок аренды в сутках: 1 час → 1/24, 7 дней → 7, 1 месяц → 30."""
    d = (desc or "").lower()
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(час|часа|часов|ч\\.|день|дня|дней|сутки|недел|месяц|month|week|day|hour|h|d|w)", d)
    if not m:
        if re.search(r"\bаренда\b", d) and re.search(r"навсегда|вечн|forever", d):
            return 0.0
        return None
    n = float(m.group(1).replace(",", "."))
    unit = m.group(2)
    if unit.startswith(("час", "ч.", "h")):
        return n / 24.0
    if unit.startswith(("день", "сутки", "day", "d")):
        return n
    if unit.startswith(("недел", "week", "w")):
        return n * 7.0
    if unit.startswith(("месяц", "month")):
        return n * 30.0
    return None


_RENT_UNIT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(час|часа|часов|день|дня|дней|сутки|недел|месяц)", re.I)


def _parse_rent_days(text: str) -> Optional[float]:
    t = text or ""
    if re.fullmatch(r"\s*\d+(?:[.,]\d+)?\s*", t):
        try:
            return float(t.replace(",", "."))  # трактуем как сутки
        except ValueError:
            return None
    m = _RENT_UNIT_RE.search(t)
    if not m:
        return None
    n = float(m.group(1).replace(",", "."))
    unit = m.group(2).lower()
    if unit.startswith(("час",)):
        return n / 24.0
    if unit.startswith(("день", "сутки")):
        return n
    if unit.startswith("недел"):
        return n * 7.0
    if unit.startswith("месяц"):
        return n * 30.0
    return None


def _fmt_days(days: float) -> str:
    if days is None:
        return "-"
    if abs(days) < 1e-9:
        return "0 (вечная)"
    if abs(days - round(days)) < 1e-9:
        d = int(round(days))
        return f"{d} дн." if d != 1 else "1 день"
    hours = days * 24
    if abs(hours - round(hours)) < 1e-6:
        return f"{int(hours)} ч."
    return f"{days:.2f} дн."


def _filter_competitors(
    items: list[dict],
    filters: dict,
    my_username: str,
    my_user_id: Optional[int] = None,
    my_lot_ids: Optional[set[int]] = None,
    lot_server: str = "",
) -> list[dict]:
    wl = {str(w).lower() for w in (filters.get("whitelist") or [])}
    kws_excl = [str(k).lower() for k in (filters.get("keywords") or [])]
    kws_incl = [str(k).lower() for k in (filters.get("match_words") or [])]
    online_only = bool(filters.get("online_only"))
    me = (my_username or "").lower()
    own_ids = my_lot_ids or set()
    srv_l = (lot_server or "").strip().lower()

    out = []
    for it in items:
        if it.get("offer_id") and it["offer_id"] in own_ids:
            continue
        if my_user_id is not None and it.get("seller_id") == my_user_id:
            continue
        seller = (it.get("seller") or "").lower()
        if me and seller == me:
            continue
        if seller and seller in wl:
            continue
        if online_only and not it.get("online"):
            continue
        if srv_l:
            it_srv = (it.get("server") or "").strip().lower()
            if it_srv and it_srv != srv_l:
                continue
        desc_l = (it.get("desc") or "").lower()
        if kws_excl and any(k in desc_l for k in kws_excl):
            continue
        if kws_incl and not any(k in desc_l for k in kws_incl):
            continue
        price = it.get("price")
        if price is None or price <= 0:
            continue
        out.append(it)
    return out


def _cheapest(items: list[dict]) -> Optional[float]:
    prices = [it["price"] for it in items if it.get("price")]
    return min(prices) if prices else None


def _detect_commission_ratio(
    items: list[dict],
    my_prices: dict[int, float],
) -> Optional[float]:
    """Сравнивает нашу цену на витрине с ценой в редакторе, чтобы учесть комиссию."""
    for it in items:
        oid = it.get("offer_id")
        if oid in my_prices and my_prices[oid] > 0:
            ratio = float(it["price"]) / float(my_prices[oid])
            if 0.85 <= ratio <= 1.50:
                return ratio
    return None


def _desired_price(
    cheapest_showcase: Optional[float],
    step: float,
    min_price: float,
    ceiling: Optional[float],
    commission_ratio: float = 1.0,
) -> Optional[float]:
    """
    Считает цену для редактора:
    нет конкурентов -> потолок (не ниже минимума),
    есть -> (цена конкурента / коэффициент витрины) - шаг, в границах [минимум, потолок].
    """
    floor = max(float(min_price), 0.0001)
    ratio = commission_ratio if 0.85 <= commission_ratio <= 1.50 else 1.0
    if cheapest_showcase is None:
        if ceiling is not None:
            return _round_price(max(float(ceiling), floor))
        return None
    market_base = float(cheapest_showcase) / ratio
    desired = market_base - float(step)
    if ceiling is not None:
        desired = min(desired, float(ceiling))
    desired = max(desired, floor)
    return _round_price(desired)


# Работа с FunPay API

def _get_profile(c: "Cardinal"):
    try:
        return c.profile or c.account.get_user(c.account.id)
    except Exception:
        logger.debug(f"[{_P}] profile", exc_info=True)
        return None


def _fast_request(c: "Cardinal") -> tuple[float, bool, Any, Any]:
    """(old_timeout, old_429_wait, account, restore_fn) - быстрые таймаут и 429."""
    old_timeout = getattr(c.account, "requests_timeout", 10)
    old_429 = getattr(c.account, "wait_on_429", True)
    try:
        c.account.requests_timeout = max(float(old_timeout or 10), 30.0)
        c.account.wait_on_429 = False
    except Exception:
        pass
    restore = lambda: (
        setattr(c.account, "requests_timeout", old_timeout),
        setattr(c.account, "wait_on_429", old_429),
    )
    return old_timeout, old_429, None, restore


def _lots_in_subcat_fresh(c: "Cardinal", subcat_id: int) -> list:
    """Свежие лоты категории одним запросом. Запасной вариант - кэш профиля."""
    _t, _r, _x, restore = _fast_request(c)
    try:
        lots = list(c.account.get_my_subcategory_lots(subcat_id))
        if lots is not None:
            return lots
    except Exception as ex:
        if _is_rate_or_block_err(ex):
            raise
        logger.debug(f"[{_P}] get_my_subcategory_lots {subcat_id}", exc_info=True)
    finally:
        try:
            restore()
        except Exception:
            pass

    prof = _get_profile(c)
    if prof:
        try:
            for subcat, lots in prof.get_sorted_lots(2).items():
                if getattr(subcat, "id", None) == subcat_id:
                    return list(lots.values())
        except Exception:
            logger.debug(f"[{_P}] get_sorted_lots", exc_info=True)
    return []


def _is_rate_or_block_err(ex: Exception) -> bool:
    return getattr(ex, "status_code", None) in (429, 403, 503)


def _trigger_cooldown(status_code: int) -> None:
    global _cooldown_until
    _cooldown_until = max(_cooldown_until, time.time() + 60.0)
    logger.warning(f"[{_P}] FunPay HTTP {status_code}, пауза 60 сек")


def _lot_fields_safe(c: "Cardinal", lot_id: int) -> tuple[Any, Optional[Exception], bool]:
    try:
        return c.account.get_lot_fields(lot_id), None, False
    except Exception as ex:
        if _is_rate_or_block_err(ex):
            _trigger_cooldown(int(getattr(ex, "status_code", 429)))
        msg = str(ex or "").lower()
        missing = "не найдено" in msg or "not found" in msg
        if missing and lot_id not in _missing_lots_notified:
            _missing_lots_notified.add(lot_id)
            _notify(f"⚠️ AutoDump: лот #{lot_id} не найден на FunPay (возможно удален)")
        return None, ex, missing


def _set_price(c: "Cardinal", lot_id: int, new_price: float) -> tuple[bool, Optional[float], bool]:
    """Сохраняет цену и проверяет перечитыванием."""
    _t, _r, _x, restore = _fast_request(c)
    try:
        return _set_price_inner(c, lot_id, new_price)
    finally:
        try:
            restore()
        except Exception:
            pass


def _set_price_inner(c: "Cardinal", lot_id: int, new_price: float) -> tuple[bool, Optional[float], bool]:
    fields, err, is_missing = _lot_fields_safe(c, lot_id)
    if err is not None or fields is None:
        if not is_missing:
            logger.error(f"[{_P}] get_lot_fields {lot_id}: {err}")
        return False, None, is_missing

    old = _parse_num(getattr(fields, "price", None))
    if old is None:
        return False, None, False
    tol = 0.00005 if old < 1.0 else 0.005
    if abs(old - new_price) < tol:
        return False, old, False

    try:
        fields.price = _round_price(new_price)
        c.account.save_lot(fields.renew_fields())
    except Exception as ex:
        if _is_rate_or_block_err(ex):
            _trigger_cooldown(int(getattr(ex, "status_code", 429)))
        logger.error(f"[{_P}] save_lot {lot_id}: {ex}")
        return False, old, False

    time.sleep(0.4)
    check, verr, _ = _lot_fields_safe(c, lot_id)
    if verr is not None or check is None:
        return False, old, False
    got = _parse_num(getattr(check, "price", None))
    vtol = 0.0005 if new_price < 1.0 else 0.02
    if got is not None and abs(got - new_price) < vtol:
        return True, old, False
    logger.warning(f"[{_P}] цена #{lot_id} не применилась: {got} != {new_price}")
    return False, old, False


# Кэш витрины по подкатегориям: subcat_id -> (ts, items)
_table_cache: dict[int, tuple[float, list[dict]]] = {}
_TABLE_TTL = 120.0


def _fetch_competitors(c: "Cardinal", subcat_id: int, use_cache: bool = True) -> Optional[list[dict]]:
    """
    Тянет витрину категории. Страницы до 5 МБ, штатный таймаут 10 с мал,
    поэтому на время запроса поднимаем его, отключаем внутренние повторы
   FunPayAPI по 429 (их до 10 штук с бэкоффом) и ведем свои с паузой.
    """
    if use_cache:
        hit = _table_cache.get(subcat_id)
        if hit and time.time() - hit[0] < _TABLE_TTL:
            return hit[1]

    path = f"lots/{subcat_id}/"
    last_err: Optional[Exception] = None
    old_timeout = getattr(c.account, "requests_timeout", 10)
    old_429 = getattr(c.account, "wait_on_429", True)
    for attempt in range(3):
        try:
            c.account.requests_timeout = max(float(old_timeout or 10), 30.0)
            c.account.wait_on_429 = False
        except Exception:
            pass
        try:
            resp = c.account.method("get", path, {"accept": "*/*"}, {}, raise_not_200=False)
        except Exception as ex:
            last_err = ex
            if _is_rate_or_block_err(ex):
                _trigger_cooldown(int(getattr(ex, "status_code", 429)))
                break
            logger.warning(f"[{_P}] fetch {path} попытка {attempt + 1}: {ex}")
            time.sleep(2.0 * (attempt + 1))
            continue
        finally:
            try:
                c.account.requests_timeout = old_timeout
                c.account.wait_on_429 = old_429
            except Exception:
                pass

        status = getattr(resp, "status_code", 200)
        if status and int(status) in (429, 403, 503):
            _trigger_cooldown(int(status))
            return None
        if status and int(status) >= 400:
            logger.warning(f"[{_P}] {path} HTTP {status}")
            return None
        page = getattr(resp, "text", None)
        if page is None:
            content = getattr(resp, "content", None)
            page = (
                content.decode("utf-8", errors="replace")
                if isinstance(content, (bytes, bytearray))
                else str(resp or "")
            )
        items = _parse_competitors(page)
        if items:
            _table_cache[subcat_id] = (time.time(), items)
            return items
        # Пустая выдача. Если это не авторизованная страница и нет лотов,
        # скорее всего FunPay отдал форму входа (протухшая сессия).
        title_m = re.search(r"<title>([^<]*)</title>", page, re.I)
        title = (title_m.group(1) if title_m else "").lower()
        if "user-link-name" not in page and re.search(
            r"вход|войти|log ?in|sign ?in", title
        ):
            logger.warning(f"[{_P}] {path} отдал страницу входа, нужен логин")
            _notify(
                f"⚠️ AutoDump: FunPay требует повторный вход (страница логина вместо "
                f"категории #{subcat_id}). Обновите golden_key."
            )
            return None
        return items

    logger.error(f"[{_P}] fetch {path} не удался: {last_err}")
    return None


# Лимиты и статистика

def _changes_last_hour() -> int:
    """Считает только боевые правки, тест лимит не расходует."""
    now = time.time()
    with _lock:
        return sum(
            1
            for ch in STATS.get("changes", [])
            if not ch.get("test") and now - ch.get("ts", 0) < 3600
        )


def _rate_ok(max_per_hour: int) -> bool:
    if max_per_hour <= 0:
        return True
    return _changes_last_hour() < max_per_hour


def _record_history(lot_id: int, price: float) -> None:
    key = str(lot_id)
    with _lock:
        hist = STATS["price_history"].setdefault(key, [])
        now = time.time()
        if hist and now - hist[-1].get("ts", 0) < 60 and abs(hist[-1].get("price", -1) - price) < 0.005:
            return
        hist.append({"ts": now, "price": price})
        if len(hist) > 50:
            del hist[:-50]


def _record_change(
    lot_id: int,
    old: Optional[float],
    new: float,
    reason: str,
    test: bool,
    target_id: str,
) -> None:
    with _lock:
        STATS["changes"].append(
            {
                "ts": time.time(),
                "lot_id": lot_id,
                "old": old,
                "new": new,
                "reason": reason,
                "test": test,
                "target": target_id,
            }
        )
        if test:
            STATS["totals"]["test"] = STATS["totals"].get("test", 0) + 1
        elif reason == "dump":
            STATS["totals"]["dump"] = STATS["totals"].get("dump", 0) + 1
        else:
            STATS["totals"]["restore"] = STATS["totals"].get("restore", 0) + 1
    _record_history(lot_id, new)


# Цикл демпинга

def _is_currency_subcat(c: "Cardinal", subcat_id: int) -> bool:
    prof = _get_profile(c)
    if not prof:
        return False
    try:
        for subcat, _lots in prof.get_sorted_lots(2).items():
            if getattr(subcat, "id", None) == subcat_id:
                tname = str(getattr(getattr(subcat, "type", None), "name", "") or "")
                return "CURRENCY" in tname.upper()
    except Exception:
        logger.debug(f"[{_P}] subcat type check", exc_info=True)
    return False


def _collect_target_batches(c: "Cardinal", target: dict) -> list[tuple[int, list]]:
    """Собирает лоты цели и группирует по подкатегориям."""
    if target.get("type") == "category":
        subcat_id = int(target.get("subcat_id") or 0)
        if not subcat_id:
            return []
        return [(subcat_id, _lots_in_subcat_fresh(c, subcat_id))]

    lot_ids = [int(x) for x in (target.get("lot_ids") or [])]
    if not lot_ids:
        return []

    prof = _get_profile(c)
    by_subcat: dict[int, list] = {}
    fresh_cache: dict[int, dict[int, Any]] = {}

    for lid in lot_ids:
        lot = None
        if prof:
            try:
                lot = prof.get_lot(lid)
            except Exception:
                lot = None
        sc_id = getattr(getattr(lot, "subcategory", None), "id", None) if lot else None
        if sc_id is None:
            fields, err, _ = _lot_fields_safe(c, lid)
            if err is not None or fields is None:
                continue
            sc_id = getattr(getattr(fields, "subcategory", None), "id", None)
            if sc_id is None:
                continue
            lot = type(
                "L",
                (),
                {
                    "id": lid,
                    "price": _parse_num(getattr(fields, "price", None)),
                    "active": getattr(fields, "active", True),
                    "server": "",
                    "description": getattr(fields, "title_ru", "") or "",
                },
            )()
        if sc_id not in fresh_cache:
            fresh_lots = _lots_in_subcat_fresh(c, sc_id)
            fresh_cache[sc_id] = {int(getattr(fl, "id", 0) or 0): fl for fl in fresh_lots}
        fresh_lot = fresh_cache[sc_id].get(lid)
        if fresh_lot is not None:
            lot = fresh_lot
        by_subcat.setdefault(sc_id, []).append(lot)

    return list(by_subcat.items())


def _run_cycle(c: "Cardinal") -> dict:
    """Один проход по всем активным целям."""
    _ensure_loaded()
    summary = {
        "checked": 0, "changed": 0, "skipped_rate": 0,
        "skipped_guard": 0, "errors": 0, "cheapest": None,
    }
    if not _cycle_lock.acquire(blocking=False):
        logger.info(f"[{_P}] цикл уже идет, пропуск")
        return summary

    try:
        if time.time() < _cooldown_until:
            logger.info(f"[{_P}] пауза после ошибки FunPay еще {int(_cooldown_until - time.time())} с")
            return summary

        with _lock:
            cfg = json.loads(json.dumps(SETTINGS))

        if not cfg.get("enabled") or not _is_active(c):
            return summary

        test_mode = bool(cfg.get("test_mode"))
        max_drop_pct = float(cfg.get("max_drop_pct", 35.0) or 0.0)
        calibrate = bool(cfg.get("calibrate_commission", True))
        my_username = getattr(c.account, "username", "") or ""
        my_user_id = getattr(c.account, "id", None)

        raw_cache: dict[int, list[dict]] = {}
        pending_by_lot: dict[int, dict] = {}
        guard_notes: list[str] = []

        with _lock:
            STATS["totals"]["cycles"] = STATS["totals"].get("cycles", 0) + 1

        for target in cfg.get("targets") or []:
            if time.time() < _cooldown_until:
                break
            if not isinstance(target, dict) or not target.get("active", True):
                continue
            tid = str(target.get("id") or "?")

            # В боевом режиме цель без заданного минимума не трогаем
            raw_min = target.get("min_price")
            if not test_mode and raw_min is None:
                guard_notes.append(f"Цель #{tid}: задайте мин. цену перед боевым режимом")
                summary["skipped_guard"] += 1
                continue

            try:
                batches = _collect_target_batches(c, target)
            except Exception as ex:
                if _is_rate_or_block_err(ex):
                    _trigger_cooldown(int(getattr(ex, "status_code", 429)))
                    break
                summary["errors"] += 1
                continue

            step = target.get("step")
            step = float(step) if step is not None else float(cfg.get("default_step", 1.0))
            min_price = float(raw_min) if raw_min is not None else float(
                cfg.get("default_min_price", 1.0)
            )
            ceiling = target.get("ceiling")
            ceiling = float(ceiling) if ceiling is not None else None
            filters = target.get("filters") or {}

            for subcat_id, my_lots in batches:
                if time.time() < _cooldown_until:
                    break
                if _is_currency_subcat(c, subcat_id):
                    continue

                if subcat_id not in raw_cache:
                    fetched = _fetch_competitors(c, subcat_id)
                    if fetched is None:
                        summary["errors"] += 1
                        continue
                    raw_cache[subcat_id] = fetched
                    time.sleep(1.0)

                table = raw_cache[subcat_id]
                own_ids = {int(getattr(l, "id", 0) or 0) for l in my_lots}

                active_lots: list[tuple[Any, float]] = []
                my_prices_map: dict[int, float] = {}
                for lot in my_lots:
                    lot_id = int(getattr(lot, "id", 0) or 0)
                    if not lot_id or getattr(lot, "active", True) is False:
                        continue
                    cur = _parse_num(getattr(lot, "price", None))
                    if cur is None:
                        fields, err, _ = _lot_fields_safe(c, lot_id)
                        if err is not None or fields is None:
                            summary["errors"] += 1
                            continue
                        if getattr(fields, "active", True) is False:
                            continue
                        cur = _parse_num(getattr(fields, "price", None))
                    if cur is None:
                        summary["errors"] += 1
                        continue
                    active_lots.append((lot, cur))
                    my_prices_map[lot_id] = cur

                ratio = 1.0
                if calibrate:
                    detected = _detect_commission_ratio(table, my_prices_map)
                    if detected is not None:
                        _commission_ratio[subcat_id] = detected
                        ratio = detected
                    elif subcat_id in _commission_ratio:
                        ratio = _commission_ratio[subcat_id]

                for lot, current in active_lots:
                    lot_id = int(getattr(lot, "id", 0) or 0)
                    _record_history(lot_id, current)
                    summary["checked"] += 1

                    lot_server = str(getattr(lot, "server", "") or "")
                    comp = _filter_competitors(
                        table,
                        filters,
                        my_username=my_username,
                        my_user_id=my_user_id,
                        my_lot_ids=own_ids,
                        lot_server=lot_server,
                    )
                    cheapest = _cheapest(comp)
                    if cheapest is not None:
                        if summary["cheapest"] is None or cheapest < summary["cheapest"]:
                            summary["cheapest"] = cheapest

                    desired = _desired_price(cheapest, step, min_price, ceiling, ratio)
                    tol = 0.00005 if current < 1.0 else 0.005
                    if desired is None or abs(desired - current) < tol:
                        continue

                    if max_drop_pct > 0 and desired < current:
                        drop_pct = (current - desired) / current * 100.0
                        if drop_pct > max_drop_pct:
                            guard_notes.append(
                                f"#{lot_id}: снижение {drop_pct:.0f}% "
                                f"({_fmt_price(current)} -> {_fmt_price(desired)}) заблокировано"
                            )
                            summary["skipped_guard"] += 1
                            continue

                    # Если один лот попал в две цели, не меняем дважды за проход
                    pending_by_lot[lot_id] = {
                        "lot_id": lot_id,
                        "old": current,
                        "new": desired,
                        "reason": "dump" if desired < current else "restore",
                        "target": tid,
                    }

        max_rate = int(cfg.get("max_changes_per_hour", 20) or 0)
        applied_notes: list[str] = []
        for item in pending_by_lot.values():
            if time.time() < _cooldown_until:
                break
            if not _rate_ok(max_rate):
                summary["skipped_rate"] += 1
                continue
            lot_id = item["lot_id"]
            if test_mode:
                _record_change(
                    lot_id, item["old"], item["new"], item["reason"], True, item["target"]
                )
                summary["changed"] += 1
                applied_notes.append(
                    f"🧪 #{lot_id}: {_fmt_price(item['old'])} -> {_fmt_price(item['new'])} "
                    f"({item['reason']})"
                )
                continue

            ok, old, _missing = _set_price(c, lot_id, item["new"])
            if ok:
                _record_change(lot_id, old, item["new"], item["reason"], False, item["target"])
                summary["changed"] += 1
                arrow = "↓" if item["reason"] == "dump" else "↑"
                applied_notes.append(
                    f"{arrow} #{lot_id}: {_fmt_price(old)} -> {_fmt_price(item['new'])}"
                )
                time.sleep(2.0)
            else:
                summary["errors"] += 1
                with _lock:
                    STATS["totals"]["errors"] = STATS["totals"].get("errors", 0) + 1

        with _lock:
            STATS["last_cycle"] = {
                "ts": time.time(),
                "checked": summary["checked"],
                "changed": summary["changed"],
                "cheapest": summary["cheapest"],
                "test": test_mode,
            }
        _save_stats()

        if applied_notes and cfg.get("notify_changes", True):
            head = "🧪 AutoDump (тест)" if test_mode else "📉 AutoDump: изменения"
            lines = [f"<b>{head}</b>"]
            lines.extend(f"<code>{_esc(n)}</code>" for n in applied_notes[:15])
            if len(applied_notes) > 15:
                lines.append(f"... и еще {len(applied_notes) - 15}")
            _notify("\n".join(lines))

        if (summary["skipped_rate"] or guard_notes) and cfg.get("notify_errors", True):
            warns = []
            if summary["skipped_rate"]:
                warns.append(
                    f"⚠️ Лимит {_changes_last_hour()}/{max_rate} в час: "
                    f"{summary['skipped_rate']} лотов пропущено"
                )
            for gn in guard_notes[:5]:
                warns.append(f"🛡 {_esc(gn)}")
            _notify("\n".join(warns))

        logger.info(
            f"[{_P}] цикл: лотов {summary['checked']}, "
            f"{'тест' if test_mode else 'изменено'} {summary['changed']}, "
            f"защита {summary['skipped_guard']}, лимит {summary['skipped_rate']}, "
            f"ошибок {summary['errors']}, min={summary['cheapest']}"
        )
        return summary
    finally:
        _cycle_lock.release()


def _run_cycle_safe(c: "Cardinal") -> None:
    try:
        _run_cycle(c)
    except Exception:
        logger.error(f"[{_P}] цикл упал", exc_info=True)
        if SETTINGS.get("notify_errors", True):
            _notify("❌ AutoDump: ошибка цикла, подробности в логе")


# ─── Проверка условного лота (🩺) ──────────────────────────────
# Только чтение: ничего не создает и не пишет на FunPay.

CHK_DEFAULT: dict[str, Any] = {
    "subcat_id": None,
    "desc": "",
    "showcase_price": None,
    "edit_price": None,
    "min_price": None,
    "ceiling": None,
    "step": 1.0,
    "online_only": False,
    "auto_only": False,
    # Stars
    "qty": None,
    "method": "",
    # Steam
    "deal_type": "",
    "region": "",
    "level_min": None,
    "level_max": None,
    "rent_days": None,
    # общие фильтры
    "keywords": [],
    "match_words": [],
}

# user_id -> параметры проверки
_checks: dict[int, dict] = {}


def _check_get(user_id: int) -> dict:
    if user_id not in _checks:
        _checks[user_id] = json.loads(json.dumps(CHK_DEFAULT))
    return _checks[user_id]


def _chk_state(user_id: int, key: str) -> str:
    return f"{_P}:chk:{key}"


def _subcat_kind(subcat_id: int) -> str:
    """stars / steam / other - по ID или эвристике."""
    if subcat_id == 2418:
        return "stars"
    if subcat_id == 89:
        return "steam"
    return "other"


def _check_filter_one(
    it: dict,
    cfg: dict,
    kind: str,
) -> tuple[bool, str]:
    """
    Проверяет одно предложение конкурента под параметры условного лота.
    Возвращает (годен, причина_отсева).
    """
    desc = it.get("desc") or ""
    f_attrs = it.get("f") or {}

    if kind == "stars":
        qty, src = _stars_qty_from_attrs(f_attrs, desc)
        need_qty = cfg.get("qty")
        if qty is None:
            return False, f"количество звезд не определено ({src})"
        if need_qty is not None and abs(qty - need_qty) > 1e-6:
            if qty > need_qty:
                return False, f"пакет {_fmt_price(qty)} звёзд: для покупки {_fmt_price(need_qty)} не подходит (нет дробной продажи по той же цене)"
            return False, f"в лоте только {_fmt_price(qty)} звёзд, меньше нужных {_fmt_price(need_qty)}"
        m = cfg.get("method")
        it_m = _stars_method(f_attrs, desc)
        if m and it_m and _norm_text(it_m) != _norm_text(m):
            return False, f"способ получения «{it_m}» ≠ «{m}»"
        if m and not it_m:
            return False, "способ получения не указан"
    elif kind == "steam":
        dt = cfg.get("deal_type")
        it_dt = _steam_deal_type(f_attrs, desc)
        if dt and it_dt and dt.lower() != it_dt.lower():
            return False, f"тип сделки «{it_dt}» ≠ «{dt}»"
        if dt and not it_dt:
            return False, "тип сделки не определен"
        reg = cfg.get("region")
        it_reg = _steam_region(f_attrs, desc) or _steam_region_from_desc(desc)
        if reg and _norm_text(reg) != _norm_text(it_reg):
            if not it_reg:
                return False, "регион не указан"
            return False, f"регион «{it_reg}» ≠ «{reg}»"
        lmin, lmax = cfg.get("level_min"), cfg.get("level_max")
        if lmin is not None or lmax is not None:
            lvl = _steam_level_from_desc(desc)
            if lvl is None:
                return False, "уровень аккаунта не указан"
            if lmin is not None and lvl < lmin:
                return False, f"уровень {int(lvl)} < {int(lmin)}"
            if lmax is not None and lvl > lmax:
                return False, f"уровень {int(lvl)} > {int(lmax)}"
        rent = cfg.get("rent_days")
        if rent is not None and dt and dt.lower() == "аренда":
            it_rent = _steam_rent_days_from_desc(desc)
            if it_rent is None:
                return False, "срок аренды не указан"
            if abs(it_rent - rent) > 0.01:
                return False, f"срок аренды {_fmt_days(it_rent)} ≠ {_fmt_days(rent)}"
        if cfg.get("auto_only") and not it.get("auto"):
            return False, "нет автовыдачи"

    # общие фильтры
    if cfg.get("online_only") and not it.get("online"):
        return False, "продавец офлайн"
    kws = [k.lower() for k in (cfg.get("keywords") or [])]
    if kws and any(k in desc.lower() for k in kws):
        hit = next(k for k in kws if k in desc.lower())
        return False, f"стоп-слово «{hit}»"
    mws = [k.lower() for k in (cfg.get("match_words") or [])]
    if mws and not any(k in desc.lower() for k in mws):
        return False, "нет обязательных слов"
    return True, ""


def _run_check(c: "Cardinal", cfg: dict) -> dict:
    """Читает реальные предложения FunPay и считает решение для условного лота."""
    _ensure_loaded()
    subcat_id = int(cfg.get("subcat_id") or 0)
    rep: dict[str, Any] = {
        "ts": time.time(),
        "subcat_id": subcat_id,
        "kind": _subcat_kind(subcat_id),
        "params": cfg,
        "found": 0,
        "passed": 0,
        "rejected": [],
        "decision": None,
        "error": None,
    }
    if not subcat_id:
        rep["error"] = "не выбрана подкатегория"
        return rep

    table = _fetch_competitors(c, subcat_id, use_cache=False)
    if table is None:
        rep["error"] = "не удалось получить таблицу категории (ошибка сети / блокировка)"
        return rep
    rep["found"] = len(table)

    kind = rep["kind"]
    passed: list[dict] = []
    for it in table:
        good, reason = _check_filter_one(it, cfg, kind)
        if good:
            passed.append(it)
        else:
            rep["rejected"].append(
                {
                    "offer_id": it.get("offer_id"),
                    "seller": it.get("seller"),
                    "price": it.get("price"),
                    "desc": (it.get("desc") or "")[:120],
                    "reason": reason,
                }
            )
    rep["passed"] = len(passed)
    # в отчет оставляем до 25 отсеянных, самые дешевые первыми
    rep["rejected"].sort(key=lambda r: (r.get("price") or 1e18))
    rep["rejected_cut"] = max(0, len(rep["rejected"]) - 25)
    rep["rejected"] = rep["rejected"][:25]

    if not passed:
        rep["decision"] = {"action": "hold", "reason": "не осталось конкурентов под фильтры, менять цену нельзя"}
        return rep

    cheapest = _cheapest([{"price": p["price"]} for p in passed])
    winner = min(passed, key=lambda p: p["price"])
    rep["chosen"] = {
        "offer_id": winner.get("offer_id"),
        "seller": winner.get("seller"),
        "price": winner.get("price"),
        "desc": (winner.get("desc") or "")[:160],
        "online": winner.get("online"),
        "auto": winner.get("auto"),
        "link": f"https://funpay.com/lots/offer?id={winner.get('offer_id')}" if winner.get("offer_id") else None,
    }
    if kind == "stars":
        qty, src = _stars_qty_from_attrs(winner.get("f") or {}, winner.get("desc") or "")
        rep["chosen"]["qty"] = qty
        rep["chosen"]["qty_src"] = src
        rep["chosen"]["per_star"] = (winner["price"] / qty) if qty else None

    # Решение по ценам. Витрина конкурента → база через комиссию условного лота.
    showcase = cfg.get("showcase_price")
    edit = cfg.get("edit_price")
    ratio = 1.0
    if showcase and edit and edit > 0:
        ratio = float(showcase) / float(edit)
        if not (0.85 <= ratio <= 1.50):
            ratio = 1.0
    market_edit = float(cheapest) / ratio
    desired_edit = market_edit - float(cfg.get("step", 1.0) or 0.0)
    floor = max(float(cfg.get("min_price") or 0.0001), 0.0001)
    ceiling = cfg.get("ceiling")
    if ceiling is not None:
        desired_edit = min(desired_edit, float(ceiling))
    desired_edit = max(desired_edit, floor)
    desired_edit = _round_price(desired_edit)
    desired_showcase = _round_price(desired_edit * ratio)

    cur_edit = edit
    if cur_edit is None:
        rep["decision"] = {"action": "hold", "reason": "не задана цена в форме редактирования"}
        return rep

    # Защита от резкого обвала за один проход, как в боевом режиме
    max_drop = float(SETTINGS.get("max_drop_pct", 35.0) or 0.0)
    if abs(desired_edit - cur_edit) < 0.0001:
        action = "hold"
        reason = f"цена оптимальна: конкурент {_fmt_price(cheapest)} (витрина) → цель {_fmt_price(desired_edit)} = текущая"
    elif desired_edit < cur_edit and max_drop > 0 and (cur_edit - desired_edit) / cur_edit * 100.0 > max_drop:
        action = "hold"
        reason = (
            f"снижение до {_fmt_price(desired_edit)} это {((cur_edit - desired_edit) / cur_edit * 100):.0f}% "
            f"за проход, лимит {int(max_drop)}%: заблокировано (защита от фейк-лотов приманок)"
        )
    elif desired_edit < cur_edit:
        action = "dump"
        reason = f"конкурент {_fmt_price(cheapest)} на витрине, шаг {_fmt_price(cfg.get('step'))}: снизить"
    else:
        action = "restore"
        reason = f"конкурент {_fmt_price(cheapest)} выше цели {_fmt_price(desired_edit)}: поднять обратно" + (
            " (до потолка)" if ceiling is not None and desired_edit >= ceiling - 1e-6 else ""
        )
    rep["decision"] = {
        "action": action,
        "reason": reason,
        "current_edit": cur_edit,
        "target_edit": desired_edit,
        "target_showcase": desired_showcase,
        "ratio": ratio,
        "cheapest_showcase": cheapest,
    }
    return rep


_DECISION_TEXT = {
    "dump": "📉 Снизил бы цену",
    "restore": "📈 Поднял бы цену",
    "hold": "⏸ Оставил бы как есть",
}


def _check_report_text(rep: dict, max_changes: Optional[int] = None) -> str:
    cfg = rep.get("params") or {}
    kind = rep.get("kind")
    kind_name = {"stars": "Telegram Stars", "steam": "Steam аккаунты"}.get(kind, "Категория")
    lines = [f"🩺 <b>Проверка: {kind_name} #{rep['subcat_id']}</b>\n"]
    if rep.get("error"):
        lines.append(f"❌ {_esc(rep['error'])}")
        return "\n".join(lines)

    lines.append("<b>Параметры условного лота:</b>")
    if cfg.get("desc"):
        lines.append(f"- Описание: <code>{_esc(cfg['desc'][:120])}</code>")
    lines.append(f"- Цена на витрине: <b>{_fmt_price(cfg.get('showcase_price'))}</b>")
    lines.append(f"- Цена в форме: <b>{_fmt_price(cfg.get('edit_price'))}</b>")
    lines.append(f"- Мин: <b>{_fmt_price(cfg.get('min_price'))}</b>, потолок: <b>{_fmt_price(cfg.get('ceiling'))}</b>, шаг: <b>{_fmt_price(cfg.get('step'))}</b>")
    fl = []
    if cfg.get("online_only"):
        fl.append("онлайн")
    if cfg.get("auto_only"):
        fl.append("автовыдача")
    if kind == "stars":
        if cfg.get("qty"):
            fl.append(f"{_fmt_price(cfg['qty'])} звёзд")
        if cfg.get("method"):
            fl.append(cfg["method"])
    if kind == "steam":
        if cfg.get("deal_type"):
            fl.append(cfg["deal_type"])
        if cfg.get("region"):
            fl.append(cfg["region"])
        if cfg.get("level_min") is not None or cfg.get("level_max") is not None:
            lmin = cfg.get("level_min")
            lmax = cfg.get("level_max")
            lv = f"уровень {int(lmin) if lmin is not None else '?'}..{int(lmax) if lmax is not None else '?'}"
            fl.append(lv)
        if cfg.get("rent_days") is not None:
            fl.append(f"срок {_fmt_days(cfg['rent_days'])}")
    if cfg.get("keywords"):
        fl.append("стоп-слова: " + ", ".join(cfg["keywords"][:5]))
    if cfg.get("match_words"):
        fl.append("обязат.: " + ", ".join(cfg["match_words"][:5]))
    lines.append(f"- Фильтры: {_esc(', '.join(fl) or 'нет')}")

    lines.append(
        f"\n<b>Разбор таблицы:</b> найдено {rep['found']}, "
        f"прошло фильтры {rep['passed']}, отсеяно {rep['found'] - rep['passed']}"
    )

    # примеры отсеянных дешёвых предложений
    rej = [r for r in (rep.get("rejected") or []) if r.get("price")]
    cheaper_first = sorted(
        [r for r in rej if (rep.get("chosen") or {}).get("price") and r["price"] < rep["chosen"]["price"]],
        key=lambda r: r["price"],
    )
    if cheaper_first:
        lines.append("\n<b>Отсеяно (дешевле выбранного):</b>")
        for r in cheaper_first[:5]:
            lines.append(
                f"• {_fmt_price(r['price'])} ₽ · {_esc(r.get('seller') or '?')} · "
                f"<a href=\"https://funpay.com/lots/offer?id={r['offer_id']}\">#{r['offer_id']}</a>\n"
                f"   ↳ {_esc(r['reason'])}"
            )
        if rep.get("rejected_cut"):
            lines.append(f"<i>... и ещё {rep['rejected_cut']} отсеянных (в файле отчёта)</i>")

    ch = rep.get("chosen")
    if ch:
        lines.append("\n<b>Выбранный конкурент:</b>")
        qty = ""
        if ch.get("qty") is not None:
            qty = f" за {_fmt_price(ch['qty'])} звёзд ({_esc(ch.get('qty_src') or '')})"
        link = ch.get("link") or "-"
        lines.append(
            f"• {_esc(ch.get('seller') or '?')} · {_fmt_price(ch.get('price'))} ₽{qty} · "
            f"<a href=\"{link}\">{link}</a>"
        )

    d = rep.get("decision") or {}
    act = d.get("action")
    lines.append(f"\n<b>Решение:</b> {_DECISION_TEXT.get(act, '?')}")
    lines.append(f"{_esc(d.get('reason') or '')}")
    if act in ("dump", "restore"):
        lines.append(
            f"- Витрина: <b>{_fmt_price(cfg.get('showcase_price'))} → {_fmt_price(d.get('target_showcase'))}</b>\n"
            f"- Форма: <b>{_fmt_price(d.get('current_edit'))} → {_fmt_price(d.get('target_edit'))}</b>"
        )
    lines.append(f"\n<i>Проверка только читает данные, цены не меняются.</i>")
    return "\n".join(lines)


def _check_to_json(rep: dict) -> str:
    return json.dumps(rep, ensure_ascii=False, indent=1)


def _check_report_txt(rep: dict) -> str:
    """Плоский текст для TXT-файла."""
    cfg = rep.get("params") or {}
    kind = rep.get("kind")
    kind_name = {"stars": "Telegram Stars", "steam": "Steam accounts"}.get(kind, "Category")
    L = []
    L.append(f"AutoDump check report - {kind_name} #{rep['subcat_id']}")
    L.append(f"Time: {_ts_str(rep.get('ts', time.time()))}")
    L.append("")
    L.append("Conditional lot params:")
    L.append(f"  description: {cfg.get('desc')}")
    L.append(f"  showcase price: {cfg.get('showcase_price')}")
    L.append(f"  edit-form price: {cfg.get('edit_price')}")
    L.append(f"  min: {cfg.get('min_price')}  ceiling: {cfg.get('ceiling')}  step: {cfg.get('step')}")
    for k in ("qty", "method", "deal_type", "region", "level_min", "level_max", "rent_days"):
        if cfg.get(k) not in (None, "", []):
            L.append(f"  {k}: {cfg.get(k)}")
    for k in ("online_only", "auto_only"):
        if cfg.get(k):
            L.append(f"  {k}: true")
    for k in ("keywords", "match_words"):
        if cfg.get(k):
            L.append(f"  {k}: {', '.join(cfg[k])}")
    L.append("")
    L.append(f"Offers found: {rep.get('found')}")
    L.append(f"Passed filters: {rep.get('passed')}")
    L.append(f"Rejected: {rep.get('found', 0) - rep.get('passed', 0)}")
    L.append("")
    L.append("Rejected offers (cheapest 25):")
    for r in (rep.get("rejected") or []):
        L.append(
            f"  [{r.get('price')} rub] seller={r.get('seller')} offer=#{r.get('offer_id')} "
            f"reason={r.get('reason')} desc={r.get('desc')}"
        )
    L.append("")
    ch = rep.get("chosen") or {}
    if ch:
        L.append("Chosen competitor:")
        L.append(f"  seller: {ch.get('seller')}")
        L.append(f"  price (showcase): {ch.get('price')}")
        if ch.get("qty") is not None:
            L.append(f"  qty: {ch.get('qty')} stars (from {ch.get('qty_src')}), per star: {ch.get('per_star')}")
        L.append(f"  link: {ch.get('link')}")
        L.append(f"  desc: {ch.get('desc')}")
        L.append("")
    d = rep.get("decision") or {}
    L.append(f"Decision: {d.get('action')}")
    L.append(f"Reason: {d.get('reason')}")
    if d.get("action") in ("dump", "restore"):
        L.append(f"  target showcase price: {d.get('target_showcase')}")
        L.append(f"  target edit-form value: {d.get('target_edit')}")
        L.append(f"  commission ratio used: {d.get('ratio')}")
    if rep.get("error"):
        L.append(f"Error: {rep['error']}")
    return "\n".join(L)


def _run_check_safe(c: "Cardinal", user_id: int, cfg: dict) -> None:
    """Запускает проверку в поток, шлет отчёт и файлы."""
    chat_ids = []

    def _worker_fn():
        try:
            rep = _run_check(c, cfg)
        except Exception:
            logger.error(f"[{_P}] проверка упала", exc_info=True)
            _notify("❌ AutoDump: ошибка проверки, подробности в логе")
            return
        text = _check_report_text(rep)
        # сохраняем отчёты в хранилище плагина
        try:
            os.makedirs(_DIR, exist_ok=True)
            ts = time.strftime("%Y%m%d-%H%M%S")
            unit = "stars" if rep["kind"] == "stars" else ("steam" if rep["kind"] == "steam" else "cat")
            with open(f"{_DIR}/check-{unit}-{ts}.json", "w", encoding="utf-8") as f:
                f.write(_check_to_json(rep))
            with open(f"{_DIR}/check-{unit}-{ts}.txt", "w", encoding="utf-8") as f:
                f.write(_check_report_txt(rep))
        except OSError as e:
            logger.warning(f"[{_P}] не сохранил отчёт: {e}")
        if len(text) > 4096:
            text = text[:4090] + "..."
        _notify(text)

    threading.Thread(target=_worker_fn, daemon=True, name="AutoDump-check").start()


# Фоновый поток

def _worker(c: "Cardinal") -> None:
    STOP.wait(20)
    while not STOP.is_set():
        try:
            if _is_active(c):
                _run_cycle(c)
        except Exception:
            logger.error(f"[{_P}] worker", exc_info=True)
        with _lock:
            raw_int = SETTINGS.get("interval_sec", 300)
        try:
            interval = 300 if raw_int is None else int(raw_int)
        except (TypeError, ValueError):
            interval = 300
        STOP.wait(max(30, interval))


def start_worker(c: "Cardinal") -> None:
    global _worker_started
    if _worker_started:
        return
    _worker_started = True
    threading.Thread(
        target=_worker, args=(c,), daemon=True, name="AutoDump-worker"
    ).start()
    logger.info(f"[{_P}] v{VERSION} воркер запущен")


# Графики цен

_BLOCKS = "▁▂▃▄▅▆▇█"


def _sparkline(prices: list[float]) -> str:
    if not prices:
        return ""
    lo, hi = min(prices), max(prices)
    if hi - lo < 1e-9:
        return _BLOCKS[len(_BLOCKS) // 2] * len(prices)
    out = []
    for p in prices:
        idx = int(round((p - lo) / (hi - lo) * (len(_BLOCKS) - 1)))
        out.append(_BLOCKS[max(0, min(len(_BLOCKS) - 1, idx))])
    return "".join(out)


def _bar_chart(points: list[tuple[str, float]]) -> str:
    if not points:
        return "нет данных"
    prices = [p for _, p in points]
    lo, hi = min(prices), max(prices)
    span = (hi - lo) or 1.0
    width = 22
    lines = []
    for label, price in points:
        n = max(1, int(round((price - lo) / span * width))) if hi > lo else width
        lines.append(f"<code>{price:>8.2f}</code> |{'█' * n} {_esc(label)}")
    lines.append(f"<code>min {_fmt_price(lo)} | max {_fmt_price(hi)}</code>")
    return "\n".join(lines)


# Telegram меню и клавиатуры

def _menu_text(c: "Cardinal") -> str:
    with _lock:
        cfg = json.loads(json.dumps(SETTINGS))
        st = json.loads(json.dumps(STATS))
    pl_on = _plugin_enabled(c)
    on = "🟢" if (cfg.get("enabled") and pl_on) else "🔴"
    test = "🧪" if cfg.get("test_mode") else "⚔️"
    rate = _changes_last_hour()
    max_rate = 0 if cfg.get("max_changes_per_hour") is None else int(cfg["max_changes_per_hour"])
    rate_s = f"{rate}/{max_rate}" if max_rate > 0 else f"{rate}/∞"
    last = st.get("last_cycle") or {}
    last_s = _ts_str(last["ts"]) if last.get("ts") else "-"
    last_info = (
        f"{last_s}, лотов {last.get('checked', 0)}, "
        f"{'тест' if last.get('test') else 'изменено'} {last.get('changed', 0)}"
    )
    targets = cfg.get("targets") or []
    tcount = sum(1 for t in targets if isinstance(t, dict) and t.get("active", True))
    interval = int(cfg.get("interval_sec", 300) or 300)
    warn = ""
    if not pl_on:
        warn = "\n⚠️ <i>Плагин отключен в списке плагинов FPC</i>"
    elif _write_blocked:
        warn = "\n⚠️ <i>Запись хранилища заблокирована (битый файл)</i>"
    return (
        f"📊 <b>AutoDump v{VERSION}</b>{warn}\n\n"
        f"Цикл: {on} {'работает' if cfg.get('enabled') else 'пауза'}\n"
        f"Режим: {test} {'тест (цены не меняются)' if cfg.get('test_mode') else 'боевой'}\n"
        f"Интервал: {interval // 60} мин\n"
        f"Лимит/час: {rate_s}\n"
        f"Целей активно: {tcount}\n"
        f"Последний цикл: {last_info}\n"
        f"Всего: демпинг {st['totals'].get('dump', 0)}, "
        f"возврат {st['totals'].get('restore', 0)}, "
        f"тест {st['totals'].get('test', 0)}"
    )


def _menu_kb() -> K:
    kb = K(row_width=2)
    with _lock:
        enabled = SETTINGS.get("enabled", True)
        test_mode = SETTINGS.get("test_mode", True)
    kb.add(
        B("⏸ Пауза" if enabled else "▶️ Запуск", callback_data=f"{_P}:tg:enabled"),
        B("🧪 Тест" if test_mode else "⚔️ Боевой", callback_data=f"{_P}:tg:test_mode"),
    )
    kb.add(B("🎯 Цели", callback_data=f"{_P}:tlist:0"),
           B("🔄 Цикл сейчас", callback_data=f"{_P}:run"))
    kb.add(B("🩺 Проверка", callback_data=f"{_P}:chk:open"))
    kb.add(B("📈 Статистика", callback_data=f"{_P}:stats"),
           B("📊 Графики", callback_data=f"{_P}:chartsall:0"))
    kb.add(B("⚙️ Настройки", callback_data=f"{_P}:set"),
           B("❓ Помощь", callback_data=f"{_P}:help"))
    return kb


def _settings_text() -> str:
    with _lock:
        cfg = json.loads(json.dumps(SETTINGS))
    drop = float(cfg.get("max_drop_pct", 35.0) or 0)
    return (
        f"⚙️ <b>Настройки AutoDump</b>\n\n"
        f"Интервал: <b>{int(cfg.get('interval_sec', 300)) // 60}</b> мин\n"
        f"Шаг демпинга: <b>{_fmt_price(cfg.get('default_step', 1.0))}</b>\n"
        f"Мин. цена (умолчание): <b>{_fmt_price(cfg.get('default_min_price', 1.0))}</b>\n"
        f"Лимит изменений/час: <b>{cfg.get('max_changes_per_hour', 20)}</b> (0 = без лимита)\n"
        f"Макс. снижение за раз: <b>{int(drop)}%</b> (0 = выкл)\n"
        f"Учет комиссии витрины: {'🟢' if cfg.get('calibrate_commission', True) else '🔴'}\n"
        f"Уведомления (изменения / ошибки): "
        f"{'🟢' if cfg.get('notify_changes') else '🔴'} / "
        f"{'🟢' if cfg.get('notify_errors') else '🔴'}"
    )


def _settings_kb() -> K:
    with _lock:
        cfg = json.loads(json.dumps(SETTINGS))
    kb = K(row_width=2)
    kb.add(
        B(f"⏱ {int(cfg.get('interval_sec', 300)) // 60} мин", callback_data=f"{_P}:gset:interval"),
        B(f"📏 Шаг: {_fmt_price(cfg.get('default_step', 1.0))}", callback_data=f"{_P}:gset:step"),
    )
    kb.add(
        B(f"🔒 Мин: {_fmt_price(cfg.get('default_min_price', 1.0))}", callback_data=f"{_P}:gset:min_price"),
        B(f"🚦 Лимит: {cfg.get('max_changes_per_hour', 20)}", callback_data=f"{_P}:gset:rate"),
    )
    kb.add(
        B(f"🛡 Макс. обвал: {int(cfg.get('max_drop_pct', 35) or 0)}%", callback_data=f"{_P}:gset:drop"),
        B(f"💹 Комиссия: {'🟢' if cfg.get('calibrate_commission', True) else '🔴'}",
          callback_data=f"{_P}:tg:calibrate_commission"),
    )
    kb.add(
        B(f"🔔 Изм.: {'🟢' if cfg.get('notify_changes') else '🔴'}",
          callback_data=f"{_P}:tg:notify_changes"),
        B(f"🔔 Ошибки: {'🟢' if cfg.get('notify_errors') else '🔴'}",
          callback_data=f"{_P}:tg:notify_errors"),
    )
    kb.add(B("◀️ Назад", callback_data=f"{_P}:menu"))
    return kb


def _targets_text(offset: int = 0) -> str:
    with _lock:
        targets = [t for t in (SETTINGS.get("targets") or []) if isinstance(t, dict)]
    if not targets:
        return "🎯 <b>Цели демпинга</b>\n\nПока пусто. Добавьте категорию или отдельные лоты."
    lines = [f"🎯 <b>Цели демпинга</b> ({len(targets)})\n"]
    for t in targets[offset:offset + MAX_ON_PAGE]:
        act = "🟢" if t.get("active", True) else "🔴"
        if t.get("type") == "category":
            label = f"Категория #{t.get('subcat_id')}"
        else:
            ids = t.get("lot_ids") or []
            label = f"Лоты {', '.join(str(i) for i in ids[:4])}"
            if len(ids) > 4:
                label += f" (+{len(ids) - 4})"
        warn = " ⚠️без мин." if t.get("min_price") is None else ""
        lines.append(
            f"{act} <b>{_esc(label)}</b>: мин {_fmt_price(t.get('min_price'))}, "
            f"потолок {_fmt_price(t.get('ceiling'))}, шаг {_fmt_price(t.get('step'))}{warn}"
        )
    return "\n".join(lines)


def _add_pager(kb: K, offset: int, total: int, cb_prefix: str) -> None:
    if total <= MAX_ON_PAGE:
        return
    row = []
    if offset > 0:
        row.append(B("⬅️", callback_data=f"{cb_prefix}:{max(0, offset - MAX_ON_PAGE)}"))
    page = offset // MAX_ON_PAGE + 1
    pages = (total - 1) // MAX_ON_PAGE + 1
    row.append(B(f"{page}/{pages}", callback_data=CBT.EMPTY))
    if offset + MAX_ON_PAGE < total:
        row.append(B("➡️", callback_data=f"{cb_prefix}:{offset + MAX_ON_PAGE}"))
    kb.row(*row)


def _targets_kb(offset: int = 0) -> K:
    with _lock:
        targets = [t for t in (SETTINGS.get("targets") or []) if isinstance(t, dict)]
    kb = K(row_width=1)
    for t in targets[offset:offset + MAX_ON_PAGE]:
        act = "🟢" if t.get("active", True) else "🔴"
        if t.get("type") == "category":
            label = f"{act} Категория #{t.get('subcat_id')}"
        else:
            ids = t.get("lot_ids") or []
            label = f"{act} Лоты {', '.join(str(i) for i in ids[:3])}"
            if len(ids) > 3:
                label += "..."
        kb.add(B(label[:64], callback_data=f"{_P}:topen:{t.get('id')}"))
    _add_pager(kb, offset, len(targets), f"{_P}:tlist")
    kb.row(
        B("➕ Категория", callback_data=f"{_P}:taddc:0"),
        B("➕ Лоты", callback_data=f"{_P}:taddl:0"),
    )
    kb.add(B("◀️ Назад", callback_data=f"{_P}:menu"))
    return kb


def _target_text(t: dict) -> str:
    filters = t.get("filters") or {}
    wl = filters.get("whitelist") or []
    kws = filters.get("keywords") or []
    incl = filters.get("match_words") or []
    if t.get("type") == "category":
        head = f"🎯 Категория #{t.get('subcat_id')}"
    else:
        ids = t.get("lot_ids") or []
        head = f"🎯 Лоты: {', '.join(str(i) for i in ids)}"
    min_s = (
        _fmt_price(t.get("min_price"))
        if t.get("min_price") is not None
        else "не задан (в боевом режиме нужна своя мин. цена)"
    )
    return (
        f"<b>{_esc(head)}</b>\n\n"
        f"Статус: {'🟢 активна' if t.get('active', True) else '🔴 пауза'}\n"
        f"Мин. цена: <b>{_esc(min_s)}</b>\n"
        f"Потолок: <b>{_fmt_price(t.get('ceiling'))}</b>\n"
        f"Шаг: <b>{_fmt_price(t.get('step', SETTINGS.get('default_step', 1.0)))}</b>\n\n"
        f"Фильтры конкурентов:\n"
        f"- Только онлайн: {'🟢' if filters.get('online_only') else '🔴'}\n"
        f"- Белый список ({len(wl)}): {_esc(', '.join(wl[:8]) or '-')}\n"
        f"- Стоп-слова ({len(kws)}): {_esc(', '.join(kws[:8]) or '-')}\n"
        f"- Обязательные слова ({len(incl)}): {_esc(', '.join(incl[:8]) or '-')}"
    )


def _target_kb(t: dict) -> K:
    tid = t.get("id")
    filters = t.get("filters") or {}
    kb = K(row_width=2)
    kb.add(
        B("⏸ Пауза" if t.get("active", True) else "▶️ Активировать", callback_data=f"{_P}:tt:{tid}"),
        B("📊 Графики", callback_data=f"{_P}:charts:{tid}:0"),
    )
    kb.add(
        B(f"🔒 Мин: {_fmt_price(t.get('min_price'))}", callback_data=f"{_P}:tset:{tid}:min_price"),
        B(f"⬆️ Потолок: {_fmt_price(t.get('ceiling'))}", callback_data=f"{_P}:tset:{tid}:ceiling"),
    )
    kb.add(
        B(f"📏 Шаг: {_fmt_price(t.get('step', SETTINGS.get('default_step', 1.0)))}",
          callback_data=f"{_P}:tset:{tid}:step"),
        B(f"🌐 Онлайн: {'🟢' if filters.get('online_only') else '🔴'}",
          callback_data=f"{_P}:tf:{tid}:online"),
    )
    kb.add(
        B(f"📋 Белый ({len(filters.get('whitelist') or [])})",
          callback_data=f"{_P}:tset:{tid}:whitelist"),
        B(f"🚫 Стоп-слова ({len(filters.get('keywords') or [])})",
          callback_data=f"{_P}:tset:{tid}:keywords"),
    )
    kb.add(B(f"🔎 Обязат. слова ({len(filters.get('match_words') or [])})",
             callback_data=f"{_P}:tset:{tid}:match_words"))
    kb.row(
        B("🗑 Удалить", callback_data=f"{_P}:tdel:{tid}"),
        B("◀️ К целям", callback_data=f"{_P}:tlist:0"),
    )
    return kb


def _stats_text() -> str:
    with _lock:
        st = json.loads(json.dumps(STATS))
        max_rate = int(SETTINGS.get("max_changes_per_hour", 20) or 0)
    t = st.get("totals") or {}
    last = st.get("last_cycle") or {}
    recent = (st.get("changes") or [])[-10:]
    lines = [
        "📈 <b>Статистика AutoDump</b>\n",
        f"Проходов: {t.get('cycles', 0)}",
        f"Демпинг: {t.get('dump', 0)}, возврат: {t.get('restore', 0)}",
        f"Тест: {t.get('test', 0)}, ошибок: {t.get('errors', 0)}",
        f"За час: {_changes_last_hour()}/{max_rate or '∞'}",
    ]
    if last.get("ts"):
        lines.append(
            f"Последний: {_ts_str(last['ts'])}, лотов {last.get('checked', 0)}, "
            f"{'тест' if last.get('test') else 'изменено'} {last.get('changed', 0)}, "
            f"min={_fmt_price(last.get('cheapest'))}"
        )
    if recent:
        lines.append("\n<b>Последние изменения:</b>")
        for ch in reversed(recent):
            mark = "🧪" if ch.get("test") else ("↓" if ch.get("reason") == "dump" else "↑")
            lines.append(
                f"{mark} {_ts_str(ch.get('ts', 0))} #{ch.get('lot_id')}: "
                f"{_fmt_price(ch.get('old'))} -> {_fmt_price(ch.get('new'))}"
            )
    else:
        lines.append("\nИзменений пока нет.")
    return "\n".join(lines)


def _target_lot_keys(c: "Cardinal", t: dict) -> Optional[set[str]]:
    if t.get("type") == "lot":
        return {str(int(x)) for x in (t.get("lot_ids") or [])}
    sid = int(t.get("subcat_id") or 0)
    if not sid:
        return None
    prof = _get_profile(c)
    if not prof:
        return None
    try:
        for sc, lots in prof.get_sorted_lots(2).items():
            if getattr(sc, "id", None) == sid:
                return {str(int(lid)) for lid in lots.keys()}
    except Exception:
        pass
    return None


def _charts_kb(t: dict | None, offset: int = 0) -> K:
    with _lock:
        hist = dict(STATS.get("price_history") or {})
    allowed = _target_lot_keys(_cardinal, t) if t is not None else None
    items = []
    for key, points in hist.items():
        if allowed is not None and key not in allowed:
            continue
        if isinstance(points, list) and points:
            items.append((key, points[-1].get("ts", 0)))
    items.sort(key=lambda x: x[1], reverse=True)

    kb = K(row_width=1)
    for key, _ts in items[offset:offset + MAX_ON_PAGE]:
        cb = f"{_P}:chart:{t.get('id')}:{key}" if t is not None else f"{_P}:chartall:{key}"
        kb.add(B(f"Лот #{key}", callback_data=cb))
    if t is not None:
        _add_pager(kb, offset, len(items), f"{_P}:charts:{t.get('id')}")
        kb.add(B("◀️ К цели", callback_data=f"{_P}:topen:{t.get('id')}"))
    else:
        _add_pager(kb, offset, len(items), f"{_P}:chartsall")
        kb.add(B("◀️ Назад", callback_data=f"{_P}:menu"))
    return kb


def _check_menu_text(chk: dict) -> str:
    sid = chk.get("subcat_id")
    kind = _subcat_kind(sid) if sid else ""
    lines = [
        "🩺 <b>Проверка цены (только чтение)</b>\n",
        f"Подкатегория: <b>{'#' + str(sid) if sid else 'не выбрана'}</b>"
        + (f" ({'Telegram Stars' if kind == 'stars' else 'Steam аккаунты' if kind == 'steam' else ''})" if kind in ("stars", "steam") else ""),
        f"Описание: <code>{_esc(chk.get('desc') or 'не задано')[:100]}</code>",
        f"Цена на витрине: <b>{_fmt_price(chk.get('showcase_price'))}</b>",
        f"Цена в форме: <b>{_fmt_price(chk.get('edit_price'))}</b>",
        f"Мин: <b>{_fmt_price(chk.get('min_price'))}</b> · Потолок: <b>{_fmt_price(chk.get('ceiling'))}</b> · Шаг: <b>{_fmt_price(chk.get('step'))}</b>",
        "",
        "<b>Фильтры конкурентов:</b>",
        f"- Только онлайн: {'🟢' if chk.get('online_only') else '🔴'}",
    ]
    if kind == "stars":
        lines.append(f"- Количество: {_fmt_price(chk.get('qty'))} звёзд")
        lines.append(f"- Способ: {_esc(chk.get('method') or 'любой')}")
    elif kind == "steam":
        lines.append(f"- Тип сделки: {_esc(chk.get('deal_type') or 'любой')}")
        lines.append(f"- Регион: {_esc(chk.get('region') or 'любой')}")
        lmin, lmax = chk.get("level_min"), chk.get("level_max")
        lines.append(
            f"- Уровень: {_esc(str(int(lmin)) if lmin is not None else '?')}..{_esc(str(int(lmax)) if lmax is not None else '?')}"
        )
        if chk.get("rent_days") is not None:
            lines.append(f"- Срок аренды: {_fmt_days(chk['rent_days'])}")
        lines.append(f"- Только автовыдача: {'🟢' if chk.get('auto_only') else '🔴'}")
    lines.append(f"- Стоп-слова ({len(chk.get('keywords') or [])}): {_esc(', '.join((chk.get('keywords') or [])[:6]) or '-')}")
    lines.append(f"- Обязательные ({len(chk.get('match_words') or [])}): {_esc(', '.join((chk.get('match_words') or [])[:6]) or '-')}")
    lines.append("\nЗадайте параметры и нажмите «▶️ Проверить». Реальные лоты и цены не меняются.")
    return "\n".join(lines)


def _check_menu_kb(chk: dict) -> K:
    sid = chk.get("subcat_id") or 0
    kind = _subcat_kind(sid) if sid else ""
    kb = K(row_width=2)
    kb.add(B("📂 Подкатегория", callback_data=f"{_P}:chk:subcat"))
    kb.add(
        B("📝 Описание", callback_data=f"{_P}:chk:set:desc"),
        B("💴 Витрина", callback_data=f"{_P}:chk:set:showcase_price"),
    )
    kb.add(
        B("✏️ Форма", callback_data=f"{_P}:chk:set:edit_price"),
        B("🔒 Мин", callback_data=f"{_P}:chk:set:min_price"),
    )
    kb.add(
        B("⬆️ Потолок", callback_data=f"{_P}:chk:set:ceiling"),
        B("📏 Шаг", callback_data=f"{_P}:chk:set:step"),
    )
    kb.add(
        B(f"🌐 Онлайн: {'🟢' if chk.get('online_only') else '🔴'}", callback_data=f"{_P}:chk:t:online_only"),
        B(f"🚫 Стоп-слова ({len(chk.get('keywords') or [])})", callback_data=f"{_P}:chk:set:keywords"),
    )
    kb.add(
        B(f"🔎 Обязат. ({len(chk.get('match_words') or [])})", callback_data=f"{_P}:chk:set:match_words"),
        B("🧹 Сброс", callback_data=f"{_P}:chk:reset"),
    )
    if kind == "stars":
        kb.add(
            B(f"📦 Кол-во: {_fmt_price(chk.get('qty')) or '-'}", callback_data=f"{_P}:chk:set:qty"),
            B("🔧 Способ", callback_data=f"{_P}:chk:method"),
        )
    elif kind == "steam":
        kb.add(
            B("🔧 Тип", callback_data=f"{_P}:chk:dealtype"),
            B("🌍 Регион", callback_data=f"{_P}:chk:set:region"),
        )
        kb.add(B("📊 Уровень", callback_data=f"{_P}:chk:level"))
        kb.add(
            B("⏳ Срок", callback_data=f"{_P}:chk:rent"),
            B(f"🤖 Авто: {'🟢' if chk.get('auto_only') else '🔴'}", callback_data=f"{_P}:chk:t:auto_only"),
        )
    ready = bool(chk.get("subcat_id") and chk.get("edit_price"))
    ready_mark = "✅" if ready else "⚠️"
    kb.row(
        B(f"{ready_mark} ▶️ Проверить", callback_data=f"{_P}:chk:run"),
    )
    kb.row(B("◀️ В меню", callback_data=f"{_P}:menu"))
    return kb


def _help_text() -> str:
    return (
        "❓ <b>Как работает AutoDump</b>\n\n"
        "1. Раз в N минут читает таблицу конкурентов категории.\n"
        "2. Убирает свои лоты, оффлайн (если включено), белый список и стоп-слова.\n"
        "3. Если свой лот виден на витрине, учитывает комиссию покупателя.\n"
        "4. Ставит цену на <b>шаг</b> ниже самого дешевого конкурента, "
        "но не ниже <b>минимума</b>.\n"
        "5. Когда рынок растет, поднимает цену обратно до <b>потолка</b>.\n\n"
        "<b>Защита:</b>\n"
        "- тестовый режим (по умолчанию) только считает и не трогает FunPay;\n"
        "- цель без заданного минимума в боевом режиме пропускается;\n"
        "- блок резкого снижения за один проход от фейк-лотов;\n"
        "- лимит изменений в час."
    )


# Ввод значений через состояния FPC

_GSET_KEYS = {
    "interval": (f"{_P}:g:interval", "Введите интервал в минутах (минимум 1):"),
    "step": (f"{_P}:g:step", "Введите шаг демпинга (например 1 или 0.5):"),
    "min_price": (f"{_P}:g:min", "Введите глобальную минимальную цену (>= 0.0001):"),
    "rate": (f"{_P}:g:rate", "Введите лимит изменений в час (0 = без лимита):"),
    "drop": (f"{_P}:g:drop", "Макс. снижение цены за один проход в % (например 35, 0 = выкл):"),
}

_TSET_KEYS = {
    "min_price": (f"{_P}:t:min", "Введите мин. цену для цели (или '-' для сброса):"),
    "ceiling": (f"{_P}:t:ceil", "Введите потолок возврата цены (или '-' для сброса):"),
    "step": (f"{_P}:t:step", "Введите шаг для цели (или '-' для сброса):"),
    "whitelist": (f"{_P}:t:wl", "Белый список: ники через запятую. '-' очистит список:"),
    "keywords": (f"{_P}:t:kw", "Стоп-слова в описании конкурентов через запятую. '-' очистит:"),
    "match_words": (f"{_P}:t:mw", "Обязательные слова (сравнивать только с похожими). '-' очистит:"),
}


def _ask(chat_id: int, user_id: int, state: str, prompt: str, data: dict | None = None) -> None:
    tg = _cardinal.telegram
    msg = tg.bot.send_message(chat_id, prompt, reply_markup=CLEAR_STATE_BTN())
    tg.set_state(chat_id, msg.id, user_id, state, data or {})


def _clear_state(chat_id: int, user_id: int) -> None:
    tg = _cardinal.telegram
    if tg:
        tg.clear_state(chat_id, user_id, True)


def _try_delete_msg(chat_id: int, msg_id: int) -> None:
    try:
        _cardinal.telegram.bot.delete_message(chat_id, msg_id)
    except Exception:
        pass


# Обработка callback

def _find_target(tid: str) -> Optional[dict]:
    with _lock:
        for t in SETTINGS.get("targets") or []:
            if isinstance(t, dict) and str(t.get("id")) == str(tid):
                return t
    return None


def _dispatch(call: CallbackQuery) -> None:
    data = call.data or ""
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    chat_id = call.message.chat.id
    msg_id = call.message.id
    user_id = call.from_user.id
    bot = _cardinal.telegram.bot

    if action == "menu":
        _pending_lots.pop(user_id, None)
        _edit_msg(chat_id, msg_id, _menu_text(_cardinal), _menu_kb())
        bot.answer_callback_query(call.id)
        return
    if action == "set":
        _edit_msg(chat_id, msg_id, _settings_text(), _settings_kb())
        bot.answer_callback_query(call.id)
        return
    if action == "stats":
        _edit_msg(chat_id, msg_id, _stats_text(),
                  K().add(B("◀️ Назад", callback_data=f"{_P}:menu")))
        bot.answer_callback_query(call.id)
        return
    if action == "help":
        _edit_msg(chat_id, msg_id, _help_text(),
                  K().add(B("◀️ Назад", callback_data=f"{_P}:menu")))
        bot.answer_callback_query(call.id)
        return

    if action == "tg" and len(parts) >= 3:
        key = parts[2]
        with _lock:
            if key in SETTINGS:
                SETTINGS[key] = not SETTINGS[key]
        _save_cfg()
        if key in ("notify_changes", "notify_errors", "calibrate_commission"):
            _edit_msg(chat_id, msg_id, _settings_text(), _settings_kb())
        else:
            _edit_msg(chat_id, msg_id, _menu_text(_cardinal), _menu_kb())
        bot.answer_callback_query(call.id)
        return

    if action == "run":
        bot.answer_callback_query(call.id, "Запускаю цикл...")
        threading.Thread(
            target=_run_cycle_safe, args=(_cardinal,), daemon=True, name="AutoDump-manual"
        ).start()
        return

    if action == "gset" and len(parts) >= 3:
        key = parts[2]
        if key in _GSET_KEYS:
            state, prompt = _GSET_KEYS[key]
            _ask(chat_id, user_id, state, prompt, {"key": key, "menu_msg": msg_id})
            bot.answer_callback_query(call.id)
        else:
            bot.answer_callback_query(call.id, "Неизвестный параметр", show_alert=True)
        return

    if action == "tlist":
        _pending_lots.pop(user_id, None)
        offset = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
        _edit_msg(chat_id, msg_id, _targets_text(offset), _targets_kb(offset))
        bot.answer_callback_query(call.id)
        return

    if action == "topen" and len(parts) >= 3:
        t = _find_target(parts[2])
        if not t:
            bot.answer_callback_query(call.id, "Цель не найдена", show_alert=True)
            return
        _edit_msg(chat_id, msg_id, _target_text(t), _target_kb(t))
        bot.answer_callback_query(call.id)
        return

    if action == "tt" and len(parts) >= 3:
        t = _find_target(parts[2])
        if t:
            with _lock:
                t["active"] = not t.get("active", True)
            _save_cfg()
            _edit_msg(chat_id, msg_id, _target_text(t), _target_kb(t))
        bot.answer_callback_query(call.id)
        return

    if action == "tf" and len(parts) >= 4:
        t = _find_target(parts[2])
        if t:
            with _lock:
                filters = t.setdefault("filters", {})
                filters["online_only"] = not filters.get("online_only", False)
            _save_cfg()
            _edit_msg(chat_id, msg_id, _target_text(t), _target_kb(t))
        bot.answer_callback_query(call.id)
        return

    if action == "tset" and len(parts) >= 4:
        t = _find_target(parts[2])
        key = parts[3]
        if t and key in _TSET_KEYS:
            state, prompt = _TSET_KEYS[key]
            _ask(chat_id, user_id, state, prompt, {"tid": t["id"], "key": key, "menu_msg": msg_id})
            bot.answer_callback_query(call.id)
        else:
            bot.answer_callback_query(call.id, "Неизвестный параметр", show_alert=True)
        return

    if action == "tdel" and len(parts) >= 3:
        t = _find_target(parts[2])
        if not t:
            bot.answer_callback_query(call.id, "Цель не найдена", show_alert=True)
            return
        head = (
            f"Категория #{t.get('subcat_id')}" if t.get("type") == "category"
            else f"Лоты {t.get('lot_ids')}"
        )
        kb = K(row_width=2)
        kb.add(
            B("🗑 Да, удалить", callback_data=f"{_P}:tdelc:{t['id']}"),
            B("Отмена", callback_data=f"{_P}:topen:{t['id']}"),
        )
        _edit_msg(
            chat_id, msg_id,
            f"Удалить цель <b>{_esc(head)}</b>? Цены на FunPay не изменятся.", kb
        )
        bot.answer_callback_query(call.id)
        return

    if action == "tdelc" and len(parts) >= 3:
        with _lock:
            targets = SETTINGS.get("targets") or []
            SETTINGS["targets"] = [
                t for t in targets
                if not (isinstance(t, dict) and str(t.get("id")) == str(parts[2]))
            ]
        _save_cfg()
        _edit_msg(chat_id, msg_id, _targets_text(0), _targets_kb(0))
        bot.answer_callback_query(call.id, "Удалено")
        return

    if action == "chartsall":
        offset = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
        _edit_msg(chat_id, msg_id, "📊 <b>Графики цен</b>\n\nВыберите лот:", _charts_kb(None, offset))
        bot.answer_callback_query(call.id)
        return

    if action == "charts" and len(parts) >= 3:
        t = _find_target(parts[2])
        offset = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
        _edit_msg(chat_id, msg_id, "📊 <b>Графики цен цели</b>\n\nВыберите лот:", _charts_kb(t, offset))
        bot.answer_callback_query(call.id)
        return

    if action == "chartall" and len(parts) >= 3:
        _send_chart(chat_id, msg_id, parts[2], None)
        bot.answer_callback_query(call.id)
        return

    if action == "chart" and len(parts) >= 4:
        _send_chart(chat_id, msg_id, parts[3], parts[2])
        bot.answer_callback_query(call.id)
        return

    if action == "taddc":
        offset = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
        _render_cat_picker(chat_id, msg_id, offset)
        bot.answer_callback_query(call.id)
        return

    if action == "pickc" and len(parts) >= 3 and parts[2].isdigit():
        t = _create_category_target(int(parts[2]))
        _edit_msg(chat_id, msg_id, _target_text(t), _target_kb(t))
        bot.answer_callback_query(call.id, "Добавлено")
        return

    if action == "addcmanual":
        _ask(
            chat_id, user_id, f"{_P}:subcat",
            "Пришлите ID подкатегории или ссылку вида https://funpay.com/lots/123/",
            {"menu_msg": msg_id},
        )
        bot.answer_callback_query(call.id)
        return

    if action == "taddl":
        offset = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
        if len(parts) < 3 or offset == 0:
            _pending_lots.setdefault(user_id, [])
        _render_lot_picker(chat_id, msg_id, user_id, offset)
        bot.answer_callback_query(call.id)
        return

    if action == "pickl" and len(parts) >= 3 and parts[2].isdigit():
        lot_id = int(parts[2])
        offset = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
        sel = _pending_lots.setdefault(user_id, [])
        if lot_id in sel:
            sel.remove(lot_id)
        else:
            sel.append(lot_id)
        _render_lot_picker(chat_id, msg_id, user_id, offset)
        bot.answer_callback_query(call.id)
        return

    if action == "lotsdone":
        sel = _pending_lots.pop(user_id, [])
        if not sel:
            bot.answer_callback_query(call.id, "Не выбрано ни одного лота", show_alert=True)
            return
        t = _create_lots_target(sel)
        _edit_msg(chat_id, msg_id, _target_text(t), _target_kb(t))
        bot.answer_callback_query(call.id, "Добавлено")
        return

    if action == "lotmanual":
        _ask(
            chat_id, user_id, f"{_P}:lotids",
            "Пришлите ID лотов через запятую (https://funpay.com/lots/offer?id=...):",
            {"menu_msg": msg_id},
        )
        bot.answer_callback_query(call.id)
        return

    # ─── Проверка (🩺) ───────────────────────────────
    if action == "chk" and len(parts) >= 3:
        sub = parts[2]
        chk = _check_get(user_id)
        if sub == "open":
            _edit_msg(chat_id, msg_id, _check_menu_text(chk), _check_menu_kb(chk))
            bot.answer_callback_query(call.id)
            return
        if sub == "reset":
            _checks.pop(user_id, None)
            _edit_msg(chat_id, msg_id, _check_menu_text(_check_get(user_id)), _check_menu_kb(_check_get(user_id)))
            bot.answer_callback_query(call.id, "Сброшено")
            return
        if sub == "subcat":
            _ask(
                chat_id, user_id, _chk_state(user_id, "subcat"),
                "Пришлите ID подкатегории или ссылку "
                "(например https://funpay.com/lots/89/ - Steam аккаунты, 2418 - Telegram Stars):",
                {"menu_msg": msg_id},
            )
            bot.answer_callback_query(call.id)
            return
        if sub == "set" and len(parts) >= 4:
            key = parts[3]
            prompts = {
                "desc": "Опишите условный лот (название, ключевые характеристики):",
                "showcase_price": "Текущая цена на витрине (например 190.5):",
                "edit_price": "Цена в форме редактирования лота (без комиссии, например 172.2):",
                "min_price": "Минимальная цена (ниже неё плагин не опустит):",
                "ceiling": "Потолок - цена возврата при росте рынка:",
                "step": "Шаг демпинга (например 1):",
                "qty": "Количество звёзд в условном лоте (например 50):",
                "region": "Регион (например Турция, Россия, Украина):",
                "keywords": "Стоп-сла для конкурентов через запятую:",
                "match_words": "Обязательные слова в описании конкурентов через запятую:",
            }
            if key in prompts:
                _ask(chat_id, user_id, _chk_state(user_id, key), prompts[key], {"menu_msg": msg_id, "key": key})
                bot.answer_callback_query(call.id)
            else:
                bot.answer_callback_query(call.id, "Неизвестный параметр", show_alert=True)
            return
        if sub == "t" and len(parts) >= 4:
            key = parts[3]
            if key in ("online_only", "auto_only"):
                chk[key] = not chk.get(key, False)
                _edit_msg(chat_id, msg_id, _check_menu_text(chk), _check_menu_kb(chk))
            bot.answer_callback_query(call.id)
            return
        if sub == "method":
            kb = K(row_width=2)
            for m in ("По username", "Подарком", "С заходом на аккаунт"):
                kb.add(B(m, callback_data=f"{_P}:chk:pickm:{m}"))
            _edit_msg(chat_id, msg_id, "Способ получения:", kb)
            bot.answer_callback_query(call.id)
            return
        if sub == "pickm" and len(parts) >= 4:
            chk["method"] = parts[3]
            _edit_msg(chat_id, msg_id, _check_menu_text(chk), _check_menu_kb(chk))
            bot.answer_callback_query(call.id, "Способ задан")
            return
        if sub == "dealtype":
            kb = K(row_width=2)
            for t in ("Продажа", "Аренда"):
                kb.add(B(t, callback_data=f"{_P}:chk:pickd:{t}"))
            _edit_msg(chat_id, msg_id, "Тип сделки:", kb)
            bot.answer_callback_query(call.id)
            return
        if sub == "pickd" and len(parts) >= 4:
            chk["deal_type"] = parts[3]
            _edit_msg(chat_id, msg_id, _check_menu_text(chk), _check_menu_kb(chk))
            bot.answer_callback_query(call.id, "Тип задан")
            return
        if sub == "level":
            _ask(
                chat_id, user_id, _chk_state(user_id, "level"),
                "Уровень аккаунта в формате «от-до» (например 10-30) или «-» для сброса:",
                {"menu_msg": msg_id},
            )
            bot.answer_callback_query(call.id)
            return
        if sub == "rent":
            _ask(
                chat_id, user_id, _chk_state(user_id, "rent"),
                "Срок аренды (например «1 день», «3 часа», «7 дней») или «-» для сброса:",
                {"menu_msg": msg_id},
            )
            bot.answer_callback_query(call.id)
            return
        if sub == "run":
            bot.answer_callback_query(call.id, "Проверяю...")
            _run_check_safe(_cardinal, user_id, chk)
            return

    bot.answer_callback_query(call.id)


def _send_chart(chat_id: int, msg_id: int, lot_key: str, tid: str | None) -> None:
    with _lock:
        hist = list((STATS.get("price_history") or {}).get(lot_key) or [])
    points = [
        (datetime.fromtimestamp(p["ts"]).strftime("%d.%m %H:%M"), float(p["price"]))
        for p in hist[-15:]
        if isinstance(p, dict) and p.get("price") is not None
    ]
    text = f"📊 <b>Лот #{_esc(lot_key)}</b>\n\n{_bar_chart(points)}"
    if len(points) >= 2:
        text += f"\n\nСпарклайн: <code>{_sparkline([p for _, p in points])}</code>"
    kb = K()
    if tid:
        kb.add(B("◀️ К цели", callback_data=f"{_P}:charts:{tid}:0"))
    else:
        kb.add(B("◀️ К списку", callback_data=f"{_P}:chartsall:0"))
    _edit_msg(chat_id, msg_id, text, kb)


# Создание целей и выбор с пагинацией

def _create_category_target(subcat_id: int) -> dict:
    with _lock:
        tid = str(int(SETTINGS.get("target_seq", 1)))
        SETTINGS["target_seq"] = int(tid) + 1
        target = {
            "id": tid,
            "type": "category",
            "subcat_id": subcat_id,
            "lot_ids": [],
            "active": True,
            "min_price": None,
            "ceiling": None,
            "step": None,
            "filters": {
                "whitelist": [],
                "keywords": [],
                "match_words": [],
                "online_only": False,
            },
        }
        SETTINGS.setdefault("targets", []).append(target)
    _save_cfg()
    logger.info(f"[{_P}] добавлена категория {subcat_id} (цель {tid})")
    return target


def _create_lots_target(lot_ids: list[int]) -> dict:
    with _lock:
        tid = str(int(SETTINGS.get("target_seq", 1)))
        SETTINGS["target_seq"] = int(tid) + 1
        target = {
            "id": tid,
            "type": "lot",
            "subcat_id": None,
            "lot_ids": list(lot_ids),
            "active": True,
            "min_price": None,
            "ceiling": None,
            "step": None,
            "filters": {
                "whitelist": [],
                "keywords": [],
                "match_words": [],
                "online_only": False,
            },
        }
        SETTINGS.setdefault("targets", []).append(target)
    _save_cfg()
    logger.info(f"[{_P}] добавлены лоты {lot_ids} (цель {tid})")
    return target


def _render_cat_picker(chat_id: int, msg_id: int, offset: int = 0) -> None:
    prof = _get_profile(_cardinal)
    subcats: list[tuple[int, str, int]] = []
    if prof:
        try:
            for sc, lots in prof.get_sorted_lots(2).items():
                sid = getattr(sc, "id", None)
                if not sid:
                    continue
                tname = str(getattr(getattr(sc, "type", None), "name", "") or "")
                if "CURRENCY" in tname.upper():
                    continue
                name = getattr(sc, "name", None) or str(sid)
                subcats.append((int(sid), str(name), len(lots)))
        except Exception:
            logger.debug(f"[{_P}] list subcats", exc_info=True)

    kb = K(row_width=1)
    for sid, name, cnt in subcats[offset:offset + MAX_ON_PAGE]:
        kb.add(B(f"{name[:45]} ({cnt} лот.)", callback_data=f"{_P}:pickc:{sid}"))
    _add_pager(kb, offset, len(subcats), f"{_P}:taddc")
    kb.add(B("✏️ Ввести ID вручную", callback_data=f"{_P}:addcmanual"))
    kb.add(B("Отмена", callback_data=f"{_P}:tlist:0"))
    text = (
        "➕ <b>Категория для демпинга</b>\n\nВыберите подкатегорию:"
        if subcats
        else "➕ <b>Категория для демпинга</b>\n\nПодкатегории не найдены, введите ID вручную."
    )
    _edit_msg(chat_id, msg_id, text, kb)


def _render_lot_picker(chat_id: int, msg_id: int, user_id: int, offset: int = 0) -> None:
    prof = _get_profile(_cardinal)
    sel = _pending_lots.get(user_id) or []
    lots: list = []
    if prof:
        try:
            lots = list(prof.get_lots())
            lots.sort(
                key=lambda item: (
                    not getattr(item, "active", True),
                    str(getattr(item, "description", "")),
                )
            )
        except Exception:
            logger.debug(f"[{_P}] list lots", exc_info=True)

    kb = K(row_width=1)
    for lot in lots[offset:offset + MAX_ON_PAGE]:
        lid = getattr(lot, "id", None)
        if not lid:
            continue
        mark = "✅" if lid in sel else "▫️"
        title = (getattr(lot, "description", None) or str(lid))[:38]
        price = _fmt_price(getattr(lot, "price", None))
        kb.add(B(f"{mark} {title} | {price}", callback_data=f"{_P}:pickl:{lid}:{offset}"))
    _add_pager(kb, offset, len(lots), f"{_P}:taddl")
    kb.row(
        B(f"✅ Готово ({len(sel)})", callback_data=f"{_P}:lotsdone"),
        B("✏️ ID вручную", callback_data=f"{_P}:lotmanual"),
    )
    kb.add(B("Отмена", callback_data=f"{_P}:tlist:0"))
    text = f"➕ <b>Лоты для демпинга</b>\n\nВыбрано: {len(sel)}. Отметьте лоты и нажмите «Готово»."
    _edit_msg(chat_id, msg_id, text, kb)


# Ввод текста

def _on_input(m: Message) -> None:
    chat_id = m.chat.id
    user_id = m.from_user.id
    bot = _cardinal.telegram.bot
    st_info = _cardinal.telegram.get_state(chat_id, user_id) or {}
    state = str(st_info.get("state") or "")
    data = st_info.get("data") or {}
    menu_msg = data.get("menu_msg")

    if m.text and m.text.startswith("/"):
        _clear_state(chat_id, user_id)
        bot.reply_to(m, "Ввод отменен")
        return

    text = (m.text or "").strip()
    _try_delete_msg(chat_id, m.id)

    if state.startswith(f"{_P}:g:"):
        key = data.get("key")
        _clear_state(chat_id, user_id)
        v = _parse_num(text)
        with _lock:
            if key == "interval":
                if v is None or v < 1:
                    bot.send_message(chat_id, "Нужно число минут >= 1")
                    return
                SETTINGS["interval_sec"] = int(v * 60)
            elif key == "step":
                if v is None or v <= 0:
                    bot.send_message(chat_id, "Нужно положительное число")
                    return
                SETTINGS["default_step"] = _round_price(v)
            elif key == "min_price":
                if v is None or v < 0.0001:
                    bot.send_message(chat_id, "Минимум >= 0.0001")
                    return
                SETTINGS["default_min_price"] = _round_price(v)
            elif key == "rate":
                if v is None or v < 0:
                    bot.send_message(chat_id, "Нужно целое >= 0")
                    return
                SETTINGS["max_changes_per_hour"] = int(v)
            elif key == "drop":
                if v is None or v < 0 or v > 99:
                    bot.send_message(chat_id, "Нужно число от 0 до 99")
                    return
                SETTINGS["max_drop_pct"] = round(v, 1)
            else:
                return
        _save_cfg()
        if menu_msg:
            _edit_msg(chat_id, menu_msg, _settings_text(), _settings_kb())
        else:
            bot.send_message(chat_id, "✅ Сохранено",
                             reply_markup=K().add(B("⚙️ Настройки", callback_data=f"{_P}:set")))
        return

    if state.startswith(f"{_P}:t:"):
        tid = str(data.get("tid") or "")
        key = str(data.get("key") or "")
        t = _find_target(tid)
        _clear_state(chat_id, user_id)
        if not t:
            bot.send_message(chat_id, "Цель не найдена")
            return
        reset = text in ("-", "—", "сброс", "reset", "")
        with _lock:
            if key in ("min_price", "ceiling", "step"):
                if reset:
                    t[key] = None
                else:
                    v = _parse_num(text)
                    if v is None or v <= 0:
                        bot.send_message(chat_id, "Нужно число > 0 или '-' для сброса")
                        return
                    t[key] = _round_price(v)
            elif key in ("whitelist", "keywords", "match_words"):
                t.setdefault("filters", {})[key] = [] if reset else _parse_str_list(text)
            else:
                return
        _save_cfg()
        if menu_msg:
            _edit_msg(chat_id, menu_msg, _target_text(t), _target_kb(t))
        else:
            bot.send_message(chat_id, "✅ Сохранено",
                             reply_markup=K().add(B("◀️ К цели", callback_data=f"{_P}:topen:{tid}")))
        return

    if state == f"{_P}:subcat":
        _clear_state(chat_id, user_id)
        m_id = re.search(r"/lots/(\d+)", text)
        subcat_id = int(m_id.group(1)) if m_id else None
        if subcat_id is None:
            nums = _parse_int_list(text)
            subcat_id = nums[0] if nums else None
        if not subcat_id:
            bot.send_message(chat_id, "Не разобрал ID. Пример: https://funpay.com/lots/123/")
            return
        t = _create_category_target(subcat_id)
        if menu_msg:
            _edit_msg(chat_id, menu_msg, _target_text(t), _target_kb(t))
        else:
            bot.send_message(chat_id, f"✅ Цель: категория #{subcat_id}",
                             reply_markup=K().add(B("◀️ К цели", callback_data=f"{_P}:topen:{t['id']}")))
        return

    if state == f"{_P}:lotids":
        _clear_state(chat_id, user_id)
        ids = _parse_int_list(text)
        if not ids:
            bot.send_message(chat_id, "Не разобрал ID. Пример: 83461237, 44482586")
            return
        t = _create_lots_target(ids)
        if menu_msg:
            _edit_msg(chat_id, menu_msg, _target_text(t), _target_kb(t))
        else:
            bot.send_message(chat_id, f"✅ Цель: лоты {', '.join(str(i) for i in ids)}",
                             reply_markup=K().add(B("◀️ К цели", callback_data=f"{_P}:topen:{t['id']}")))
        return

    # ─── ввод параметров проверки (🩺) ─────────────────────────
    if state.startswith(f"{_P}:chk:"):
        key = state.split(":", 2)[-1]
        chk = _check_get(user_id)
        _clear_state(chat_id, user_id)
        back_kb = K().add(B("🩺 К проверке", callback_data=f"{_P}:chk:open"))

        def _chk_render(chat_id_: int, menu_msg_: Any, chk_: dict) -> None:
            if menu_msg_:
                _edit_msg(chat_id_, menu_msg_, _check_menu_text(chk_), _check_menu_kb(chk_))
            else:
                _cardinal.telegram.bot.send_message(
                    chat_id_, _check_menu_text(chk_),
                    reply_markup=_check_menu_kb(chk_),
                    parse_mode="HTML", disable_web_page_preview=True,
                )

        if key == "subcat":
            m_id = re.search(r"/lots/(\d+)", text)
            subcat_id = int(m_id.group(1)) if m_id else None
            if subcat_id is None:
                nums = _parse_int_list(text)
                subcat_id = nums[0] if nums else None
            if not subcat_id:
                bot.send_message(chat_id, "Не разобрал ID. Пример: 89 или https://funpay.com/lots/2418/",
                                 reply_markup=back_kb)
                return
            chk["subcat_id"] = subcat_id
            if subcat_id in (89, 2418) and not chk.get("desc"):
                chk["desc"] = "Условный лот"
            _chk_render(chat_id, menu_msg, chk)
            return

        if key == "level":
            if text in ("-", "—", "сброс", ""):
                chk["level_min"] = None
                chk["level_max"] = None
            else:
                nums = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", text)]
                if len(nums) >= 2:
                    chk["level_min"], chk["level_max"] = min(nums[:2]), max(nums[:2])
                elif len(nums) == 1:
                    chk["level_min"] = chk["level_max"] = nums[0]
                else:
                    bot.send_message(chat_id, "Формат «от-до», например 10-30", reply_markup=back_kb)
                    return
            _chk_render(chat_id, menu_msg, chk)
            return

        if key == "rent":
            if text in ("-", "—", "сброс", ""):
                chk["rent_days"] = None
            else:
                days = _parse_rent_days(text)
                if days is None:
                    bot.send_message(chat_id, "Не разобрал срок. Пример: «1 день», «3 часа», «7 дней»",
                                     reply_markup=back_kb)
                    return
                chk["rent_days"] = days
            _chk_render(chat_id, menu_msg, chk)
            return

        if key in ("keywords", "match_words"):
            if text in ("-", "—", "сброс", ""):
                chk[key] = []
            else:
                chk[key] = _parse_str_list(text)
            _chk_render(chat_id, menu_msg, chk)
            return

        if key == "desc":
            chk["desc"] = text[:200]
            _chk_render(chat_id, menu_msg, chk)
            return

        if key == "region":
            chk["region"] = "" if text in ("-", "—", "сброс", "") else text[:60]
            _chk_render(chat_id, menu_msg, chk)
            return

        v = _parse_num_loose(text)
        if key in ("showcase_price", "edit_price", "min_price", "ceiling"):
            chk[key] = None if v is None or v <= 0 else _round_price(v)
        elif key == "step":
            chk["step"] = 1.0 if v is None or v < 0 else _round_price(v)
        elif key == "qty":
            if v is None or v <= 0:
                chk["qty"] = None
            else:
                chk["qty"] = int(v) if abs(v - int(v)) < 1e-6 else _round_price(v)
        else:
            bot.send_message(chat_id, "Неизвестный параметр", reply_markup=back_kb)
            return
        _chk_render(chat_id, menu_msg, chk)
        return


# Регистрация в Cardinal

def init_commands(cardinal: "Cardinal", *_):
    global _cardinal
    _cardinal = cardinal
    _ensure_loaded()
    if not cardinal.telegram:
        logger.info(f"[{_P}] Telegram выключен, работает только фоновый цикл")
        return
    tg, bot = cardinal.telegram, cardinal.telegram.bot

    def open_menu(m: Message):
        if not _auth(m.from_user):
            return
        try:
            _clear_state(m.chat.id, m.from_user.id)
            bot.send_message(
                m.chat.id, _menu_text(cardinal),
                reply_markup=_menu_kb(), parse_mode="HTML",
            )
        except Exception:
            logger.error(f"[{_P}] menu", exc_info=True)

    def open_settings_card(c: CallbackQuery):
        try:
            if not _auth(c.from_user):
                bot.answer_callback_query(c.id, "Нет доступа", show_alert=True)
                return
            _edit_msg(c.message.chat.id, c.message.id, _menu_text(cardinal), _menu_kb())
        except Exception:
            logger.error(f"[{_P}] settings card", exc_info=True)
        bot.answer_callback_query(c.id)

    def on_cb(call: CallbackQuery):
        try:
            _dispatch(call)
        except Exception:
            logger.error(f"[{_P}] cbq", exc_info=True)
            try:
                bot.answer_callback_query(call.id, "Произошла ошибка", show_alert=True)
            except Exception:
                pass

    def on_input_wrapped(m: Message):
        try:
            _on_input(m)
        except Exception:
            logger.error(f"[{_P}] input", exc_info=True)

    tg.msg_handler(open_menu, commands=["autodump"])
    tg.msg_handler(cmd_diag, commands=["admp_diag"])
    cardinal.add_telegram_commands(
        UUID, [("autodump", "меню демпинга цен AutoDump", True)]
    )
    tg.cbq_handler(
        open_settings_card,
        lambda c: (c.data or "").startswith(f"{CBT.PLUGIN_SETTINGS}:{UUID}") and _auth(c.from_user),
    )
    tg.cbq_handler(
        on_cb,
        lambda c: (c.data or "").startswith(f"{_P}:") and _auth(c.from_user),
    )
    tg.msg_handler(
        on_input_wrapped,
        func=lambda m: _auth(m.from_user)
        and str((_cardinal.telegram.get_state(m.chat.id, m.from_user.id) or {}).get("state", ""))
        .startswith(f"{_P}:"),
    )
    logger.info(f"[{_P}] v{VERSION} инициализирован")


def _diag_run(c: "Cardinal") -> None:
    """Замеряет каждый шаг цикла по всем целям и шлет отчет в Telegram."""
    lines = ["🛠 <b>Диагностика AutoDump</b>"]

    def timed(label: str, fn) -> None:
        t0 = time.time()
        try:
            res = fn()
            lines.append(f"✅ {label}: {time.time() - t0:.1f} с · {res}")
        except Exception as ex:
            lines.append(f"❌ {label}: {time.time() - t0:.1f} с · {type(ex).__name__}: {str(ex)[:120]}")

    with _lock:
        targets = json.loads(json.dumps(SETTINGS.get("targets") or []))
    lines.append(f"Целей: {len(targets)}")
    for t in targets:
        if not isinstance(t, dict):
            continue
        tid = str(t.get("id") or "?")
        lines.append(f"— цель #{tid} ({t.get('type')}) активна={t.get('active', True)} мин={t.get('min_price')}")

        if t.get("type") == "category":
            sid = int(t.get("subcat_id") or 0)
            if not sid:
                continue
            timed(f"  лоты категории {sid}", lambda: f"{len(_lots_in_subcat_fresh(c, sid))} шт")
            timed(f"  витрина {sid}", lambda: f"{len(_fetch_competitors(c, sid, use_cache=False) or [])} шт")
        else:
            for lid in [int(x) for x in (t.get("lot_ids") or [])]:
                timed(f"  поля лота {lid}", lambda: (
                    lambda f: f"цена={getattr(f, 'price', None)} active={getattr(f, 'active', None)}"
                )(c.account.get_lot_fields(lid)))
                batches = _collect_target_batches(c, t)
                for sc_id, lots in batches:
                    timed(f"  лоты категории {sc_id}", lambda: f"{len(lots)} шт")
                    timed(f"  витрина {sc_id}", lambda: f"{len(_fetch_competitors(c, sc_id, use_cache=False) or [])} шт")

    lines.append(f"Кулдаун: {max(0, int(_cooldown_until - time.time()))} с")
    lines.append(f"Лимит/час использован: {_changes_last_hour()}")
    _notify("\n".join(lines)[:4000])


def cmd_diag(m: Message):
    if not _auth(m.from_user):
        return
    threading.Thread(target=_diag_run, args=(_cardinal,), daemon=True, name="AutoDump-diag").start()
    _cardinal.telegram.bot.reply_to(m, "Замеряю, это займет до минуты...")


def on_post_start(c: "Cardinal", *_):
    start_worker(c)


def on_delete(c: "Cardinal", call: CallbackQuery) -> None:
    STOP.set()
    for path in (_CFG_PATH, _STATS_PATH):
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            logger.warning(f"[{_P}] не удалил {path}")
    for name in _listdir(_DIR):
        if ".bak-" in name or ".corrupt-" in name or name.startswith(".tmp-"):
            try:
                os.remove(os.path.join(_DIR, name))
            except OSError:
                pass
    try:
        os.rmdir(_DIR)
    except OSError:
        pass
    logger.info(f"[{_P}] удален")


BIND_TO_PRE_INIT = [init_commands]
BIND_TO_POST_START = [on_post_start]
BIND_TO_DELETE = on_delete
