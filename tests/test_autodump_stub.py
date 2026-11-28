"""
Стаб-тест для AutoDump.
Мокает FunPayAPI / tg_bot / telebot и проверяет метаданные, парсер, фильтры,
расчет цены, _run_cycle, блокировку записи при битом JSON и Telegram UI.

Запуск: python tests/test_autodump_stub.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import types
import uuid as _uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN = os.path.join(ROOT, "plugins", "AutoDump.py")

PASS = 0
FAIL = 0


def ok(cond: bool, name: str, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


# ─── Моки модулей FPC ──────────────────────────────────────────

def _mod(name: str) -> types.ModuleType:
    m = types.ModuleType(name)
    sys.modules[name] = m
    return m


telebot = _mod("telebot")
telebot_types = _mod("telebot.types")


class _K:
    def __init__(self, row_width: int = 3):
        self.rows: list[list] = []

    def add(self, *args, **kwargs):
        self.rows.append(list(args))
        return self

    def row(self, *args, **kwargs):
        self.rows.append(list(args))
        return self

    def all_buttons(self):
        return [b for r in self.rows for b in r]


class _B:
    def __init__(self, text=None, callback_data=None, **kw):
        self.text = text
        self.callback_data = callback_data


class _Message:
    pass


class _CallbackQuery:
    pass


telebot_types.InlineKeyboardMarkup = _K
telebot_types.InlineKeyboardButton = _B
telebot_types.Message = _Message
telebot_types.CallbackQuery = _CallbackQuery
telebot.types = telebot_types

tg_bot = _mod("tg_bot")


class _CBT:
    PLUGIN_SETTINGS = "plugin_settings"
    EDIT_PLUGIN = "edit_plugin"
    CLEAR_STATE = "clear_state"
    EMPTY = "empty"


tg_bot.CBT = _CBT
sk = _mod("tg_bot.static_keyboards")
sk.CLEAR_STATE_BTN = lambda: _K().add(_B("Отмена", callback_data=_CBT.CLEAR_STATE))


# ─── Загрузка плагина в песочнице ─────────────────────────────

sandbox = tempfile.mkdtemp(prefix="autodump_test_")
old_cwd = os.getcwd()
os.chdir(sandbox)
try:
    spec = importlib.util.spec_from_file_location("AutoDump", PLUGIN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
finally:
    os.chdir(old_cwd)


# ─── Фейковые Cardinal / Account / TGBot ───────────────────────

class FakeBot:
    def __init__(self):
        self.sent: list[dict] = []
        self.edited: list[dict] = []
        self.deleted: list[tuple[int, int]] = []
        self.answered: list[dict] = []
        self._seq = 100
        self.raise_not_modified = False

    def send_message(self, chat_id, text, reply_markup=None, **kw):
        self._seq += 1
        self.sent.append({"id": self._seq, "chat_id": chat_id, "text": text, "kb": reply_markup})
        return types.SimpleNamespace(id=self._seq, chat=types.SimpleNamespace(id=chat_id))

    def reply_to(self, msg, text, reply_markup=None, **kw):
        return self.send_message(msg.chat.id, text, reply_markup=reply_markup)

    def edit_message_text(self, text, chat_id, msg_id, reply_markup=None, **kw):
        if self.raise_not_modified:
            raise RuntimeError("Bad Request: message is not modified")
        self.edited.append({"chat_id": chat_id, "msg_id": msg_id, "text": text, "kb": reply_markup})

    def delete_message(self, chat_id, msg_id):
        self.deleted.append((chat_id, msg_id))

    def answer_callback_query(self, cid, text=None, show_alert=False):
        self.answered.append({"id": cid, "text": text, "alert": show_alert})


class FakeTG:
    def __init__(self, authorized=(111,)):
        self.bot = FakeBot()
        self.authorized_users = {int(u): {} for u in authorized}
        self.msg_handlers = []
        self.cbq_handlers = []
        self.states: dict[tuple[int, int], dict] = {}

    def msg_handler(self, fn, commands=None, func=None):
        self.msg_handlers.append((fn, commands, func))

    def cbq_handler(self, fn, func=None):
        self.cbq_handlers.append((fn, func))

    def set_state(self, chat_id, msg_id, user_id, state, data=None):
        self.states[(chat_id, user_id)] = {"state": state, "data": data or {}, "msg_id": msg_id}

    def get_state(self, chat_id, user_id):
        return self.states.get((chat_id, user_id))

    def clear_state(self, chat_id, user_id, *a):
        self.states.pop((chat_id, user_id), None)


class FakeLotFields:
    def __init__(self, lid, price, active=True, subcat_id=10, server="", title="Lot"):
        self.lot_id = lid
        self.price = price
        self.active = active
        self.subcategory = types.SimpleNamespace(id=subcat_id)
        self.server = server
        self.title_ru = title

    def renew_fields(self):
        return self


class FakeAccount:
    def __init__(self, uid=999, username="MyShop"):
        self.id = uid
        self.username = username
        self.pages: dict[int, str] = {}
        self.lots: dict[int, FakeLotFields] = {}
        self.subcat_lots: dict[int, list] = {}
        self.saved: list[tuple[int, float]] = []
        self.force_http_status: Optional[int] = None
        self.ignore_save: bool = False

    def method(self, request_method, api_method, headers, payload,
               exclude_phpsessid=False, raise_not_200=False, locale=None):
        assert isinstance(headers, dict) and payload is not None
        if self.force_http_status:
            return types.SimpleNamespace(status_code=self.force_http_status, text="")
        clean = api_method.lstrip("/")
        for sid, html in self.pages.items():
            if f"lots/{sid}/" == clean:
                return types.SimpleNamespace(status_code=200, text=html)
        return types.SimpleNamespace(status_code=404, text="")

    def get_my_subcategory_lots(self, subcat_id):
        return list(self.subcat_lots.get(subcat_id, []))

    def get_lot_fields(self, lot_id):
        if lot_id not in self.lots:
            raise RuntimeError("Предложение не найдено")
        return self.lots[lot_id]

    def save_lot(self, fields):
        if not self.ignore_save:
            self.lots[fields.lot_id].price = fields.price
            for lst in self.subcat_lots.values():
                for l in lst:
                    if l.id == fields.lot_id:
                        l.price = fields.price
        self.saved.append((fields.lot_id, fields.price))

    def get_user(self, uid):
        return None


class FakeCardinal:
    def __init__(self, with_tg=True):
        self.account = FakeAccount()
        self.telegram = FakeTG() if with_tg else None
        self.profile = None
        self.plugins = {mod.UUID: types.SimpleNamespace(enabled=True)}
        self.commands = []

    def add_telegram_commands(self, uid, cmds):
        self.commands.append((uid, cmds))


class _Subcat:
    def __init__(self, sid, name, is_currency=False):
        self.id = sid
        self.name = name
        self.type = types.SimpleNamespace(name="CURRENCY" if is_currency else "COMMON")


def _make_subcat(sid, name, is_currency=False):
    return _Subcat(sid, name, is_currency)


def _make_lot(lid, price, active=True, server="", desc="Товар", subcat=None):
    return types.SimpleNamespace(
        id=lid, price=price, active=active, server=server, description=desc, subcategory=subcat
    )


def _make_profile(subcat_map: dict):
    all_lots = {}
    for _sc, d in subcat_map.items():
        all_lots.update(d)
    return types.SimpleNamespace(
        get_sorted_lots=lambda mode: subcat_map,
        get_lots=lambda: list(all_lots.values()),
        get_lot=lambda lid: all_lots.get(lid),
    )


# ─── 1. Метаданные ────────────────────────────────────────────
print("── метаданные ──")
ok(mod.NAME == "AutoDump", "NAME")
ok(mod.VERSION == "1.1.0", "VERSION 1.1.0")
ok(bool(mod.DESCRIPTION), "DESCRIPTION")
try:
    _uuid.UUID(mod.UUID, version=4)
    ok(True, "UUID v4")
except Exception as e:
    ok(False, "UUID v4", str(e))
ok(mod.SETTINGS_PAGE is True, "SETTINGS_PAGE")
ok(callable(mod.BIND_TO_DELETE), "BIND_TO_DELETE callable")

# ─── 2. Парсер и фильтры ──────────────────────────────────────
print("── парсер и фильтры ──")
sample_html = """
<div class="tc">
  <a href="https://funpay.com/lots/offer?id=1001" class="tc-item" data-online="1">
    <div class="tc-server">Aden</div>
    <div class="tc-desc"><div class="tc-desc-text">Монеты 100к</div></div>
    <div class="tc-user"><div class="media media-user online">
      <div class="avatar-photo" data-href="https://funpay.com/users/999/"></div>
      <div class="media-body"><div class="media-user-name">MyShop</div></div>
    </div></div>
    <div class="tc-price" data-s="110.0"><div>110 ₽</div></div>
  </a>
  <a href="https://funpay.com/lots/offer?id=1002" class="tc-item" data-online="1">
    <div class="tc-server">Aden</div>
    <div class="tc-desc"><div class="tc-desc-text">Монеты 100к быстро</div></div>
    <div class="tc-user"><div class="media media-user online">
      <div class="avatar-photo" data-href="https://funpay.com/users/222/"></div>
      <div class="media-body"><div class="media-user-name">Rival1</div></div>
    </div></div>
    <div class="tc-price" data-s="105.0"><div>105 ₽</div></div>
  </a>
  <a href="https://funpay.com/lots/offer?id=1003" class="tc-item" data-online="0">
    <div class="tc-server">Cadmus</div>
    <div class="tc-desc"><div class="tc-desc-text">Монеты 100к дешёвые</div></div>
    <div class="tc-user"><div class="media media-user">
      <div class="avatar-photo" data-href="https://funpay.com/users/333/"></div>
      <div class="media-body"><div class="media-user-name">Rival2</div></div>
    </div></div>
    <div class="tc-price" data-s="50.0"><div>50 ₽</div></div>
  </a>
  <a href="https://funpay.com/lots/offer?id=1004" class="tc-item" data-online="1">
    <div class="tc-server">Aden</div>
    <div class="tc-desc"><div class="tc-desc-text">Эпик кольцо</div></div>
    <div class="tc-user"><div class="media media-user online">
      <div class="avatar-photo" data-href="https://funpay.com/users/444/"></div>
      <div class="media-body"><div class="media-user-name">FriendShop</div></div>
    </div></div>
    <div class="tc-price" data-s="99.0"><div>99 ₽</div></div>
  </a>
</div>
"""
parsed = mod._parse_competitors(sample_html)
ok(len(parsed) == 4, f"parsed 4 items (got {len(parsed)})")
ok(parsed[0]["offer_id"] == 1001 and parsed[0]["seller_id"] == 999, "offer_id + seller_id")
ok(parsed[0]["server"] == "Aden", "server extracted")

# фильтрация по серверу + белым + стоп-словам + обязательным словам + своим ID
f = mod._filter_competitors(
    parsed,
    {"whitelist": ["friendshop"], "online_only": True},
    my_username="OtherName",
    my_user_id=999,
    my_lot_ids={1001},
    lot_server="Aden",
)
ok(len(f) == 1 and f[0]["offer_id"] == 1002, f"server+wl+own_id filter (got {f})")

f_mw = mod._filter_competitors(
    parsed,
    {"match_words": ["кольцо"]},
    my_username="",
    my_user_id=999,
)
ok(len(f_mw) == 1 and f_mw[0]["offer_id"] == 1004, "match_words keeps only matching")

# калибровка комиссии: наш лот 1001 на базе 100.0, на витрине 110.0 -> k=1.10
ratio = mod._detect_commission_ratio(parsed, {1001: 100.0})
ok(ratio is not None and abs(ratio - 1.10) < 1e-6, f"commission ratio 1.10 (got {ratio})")
# целевая витринная цена конкурента 105, k=1.10, step=1 -> 105/1.10 - 1 = 94.45
d_cal = mod._desired_price(105.0, 1.0, 10.0, 200.0, commission_ratio=ratio)
ok(d_cal == 94.45, f"calibrated price 94.45 (got {d_cal})")

# ─── 3. Полный цикл _run_cycle ─────────────────────────────────
print("── _run_cycle ──")
os.chdir(sandbox)
try:
    mod._write_blocked.clear()
    mod._cooldown_until = 0.0
    mod._commission_ratio.clear()
    mod._loaded = False

    c = FakeCardinal(with_tg=True)
    sc10 = _make_subcat(10, "Монеты")
    sc20 = _make_subcat(20, "Валюта", is_currency=True)
    lot1 = _make_lot(1001, 100.0, active=True, server="Aden", subcat=sc10)
    lot_off = _make_lot(1009, 100.0, active=False, server="Aden", subcat=sc10)
    lot_cur = _make_lot(2001, 10.0, active=True, subcat=sc20)

    c.profile = _make_profile({
        sc10: {1001: lot1, 1009: lot_off},
        sc20: {2001: lot_cur},
    })
    c.account.subcat_lots[10] = [lot1, lot_off]
    c.account.subcat_lots[20] = [lot_cur]
    c.account.lots[1001] = FakeLotFields(1001, 100.0, active=True, subcat_id=10, server="Aden")
    c.account.lots[1009] = FakeLotFields(1009, 100.0, active=False, subcat_id=10, server="Aden")
    c.account.pages[10] = sample_html

    mod.init_commands(c)
    ok(len(c.commands) == 1, "telegram command registered")

    # 3a. Тестовый режим: симулирует, не вызывает save_lot
    mod.SETTINGS["test_mode"] = True
    mod.SETTINGS["max_drop_pct"] = 0.0
    mod.SETTINGS["targets"] = [
        {
            "id": "1",
            "type": "category",
            "subcat_id": 10,
            "lot_ids": [],
            "active": True,
            "min_price": 50.0,
            "ceiling": 120.0,
            "step": 1.0,
            "filters": {"whitelist": ["FriendShop"], "keywords": [], "match_words": [], "online_only": True},
        },
        {
            "id": "2",
            "type": "category",
            "subcat_id": 20,  # валютная — должна пропуститься
            "lot_ids": [],
            "active": True,
            "min_price": 1.0,
            "ceiling": 20.0,
            "step": 1.0,
            "filters": {},
        },
    ]
    res = mod._run_cycle(c)
    ok(res["checked"] == 1, f"checked 1 active non-currency lot (got {res['checked']})")
    ok(res["changed"] == 1, f"simulated 1 change (got {res['changed']})")
    ok(len(c.account.saved) == 0, "test_mode did not call save_lot")
    ok(len(c.telegram.bot.sent) >= 1, "test notification sent")

    # 3b. Защита: боевой режим пропускает цель без min_price при default_min_price=1
    mod.SETTINGS["test_mode"] = False
    mod.SETTINGS["targets"][0]["min_price"] = None
    res = mod._run_cycle(c)
    ok(res["skipped_guard"] == 1 and len(c.account.saved) == 0, "guard blocks live dump without min_price")

    # 3c. Защита от обвала (max_drop_pct=20): лот 100, конкурент на витрине 50 → блок
    mod.SETTINGS["targets"][0]["min_price"] = 10.0
    mod.SETTINGS["max_drop_pct"] = 20.0
    mod.SETTINGS["calibrate_commission"] = False
    mod.SETTINGS["targets"][0]["filters"]["online_only"] = False
    mod.SETTINGS["targets"][0]["filters"]["whitelist"] = []
    # cheapest=50 (Cadmus не совпадёт из-за Aden; меняем сервер лота на пустой)
    lot1.server = ""
    res = mod._run_cycle(c)
    ok(res["skipped_guard"] == 1 and len(c.account.saved) == 0, "bait drop >20% blocked")

    # 3d. Боевой демпинг: конкурент 105 (только онлайн, Aden), текущая 100? -> ставим 98 (через потолок 120)
    mod.SETTINGS["max_drop_pct"] = 50.0
    mod.SETTINGS["targets"][0]["filters"]["online_only"] = True
    mod.SETTINGS["targets"][0]["filters"]["whitelist"] = ["FriendShop"]
    lot1.server = "Aden"
    lot1.price = 110.0
    c.account.lots[1001].price = 110.0
    res = mod._run_cycle(c)
    ok(res["changed"] == 1 and len(c.account.saved) == 1, "live dump saved")
    ok(c.account.lots[1001].price == 104.0, f"live price set 104.0 (got {c.account.lots[1001].price})")

    # 3e. Рынок вырос (конкурентов нет -> возврат к потолку 120)
    c.account.pages[10] = "<div class='tc'></div>"
    res = mod._run_cycle(c)
    ok(c.account.lots[1001].price == 120.0, f"restore to ceiling 120 (got {c.account.lots[1001].price})")
    ok(mod.STATS["totals"]["restore"] == 1, "restore counter incremented")

    # 3f. Дубль лота в двух целях: за цикл меняется один раз
    c.account.saved.clear()
    c.account.pages[10] = sample_html
    mod.SETTINGS["targets"].append({
        "id": "3", "type": "lot", "subcat_id": None, "lot_ids": [1001], "active": True,
        "min_price": 50.0, "ceiling": 120.0, "step": 2.0,
        "filters": {"whitelist": ["FriendShop"], "keywords": [], "match_words": [], "online_only": True},
    })
    res = mod._run_cycle(c)
    ok(len(c.account.saved) == 1, f"dedup two targets on same lot (saved={len(c.account.saved)})")
    mod.SETTINGS["targets"].pop()

    # 3g. 429 cooldown
    c.account.force_http_status = 429
    res = mod._run_cycle(c)
    ok(mod._cooldown_until > time.time(), "429 triggered cooldown")
    c.account.force_http_status = None
    mod._cooldown_until = 0.0

    # ─── 4. Блокировка записи при битом хранилище ────────────────
    print("── хранилище и битый конфиг ──")
    mod._save_cfg()
    with open(mod._CFG_PATH, "w", encoding="utf-8") as f:
        f.write("{corrupt!!")
    mod._loaded = False
    mod._ensure_loaded()
    ok(mod._CFG_PATH in mod._write_blocked, "corrupt config blocks overwrite")
    ok(mod._save_cfg() is False, "save_cfg refuses write while blocked")
    with open(mod._CFG_PATH, "r", encoding="utf-8") as f:
        ok(f.read() == "{corrupt!!", "corrupt file untouched")
    # восстановление после починки
    mod._write_blocked.clear()
    mod._save_cfg()

    # ─── 5. Telegram UI: меню, пагинация, ввод, удаление ─────────
    print("── Telegram UI ──")
    tg = c.telegram
    # Проверим пагинацию в _render_lot_picker на 12 лотах (и ловим возможный NameError!)
    many_lots = {i: _make_lot(i, 10 + i, desc=f"Лот {i}") for i in range(1, 13)}
    c.profile = _make_profile({sc10: many_lots})

    def _call(data, msg_id=1):
        return types.SimpleNamespace(
            id="cb1",
            data=data,
            from_user=types.SimpleNamespace(id=111),
            message=types.SimpleNamespace(id=msg_id, chat=types.SimpleNamespace(id=111)),
        )

    mod._dispatch(_call(f"{mod._P}:menu"))
    ok(len(tg.bot.edited) >= 1 and "AutoDump v1.1.0" in tg.bot.edited[-1]["text"], "menu renders")

    mod._dispatch(_call(f"{mod._P}:taddl:0"))
    picker_kb = tg.bot.edited[-1]["kb"]
    lot_btns = [b for b in picker_kb.all_buttons() if (b.callback_data or "").startswith(f"{mod._P}:pickl:")]
    pager_btns = [b for b in picker_kb.all_buttons() if b.text in ("1/2", "➡️")]
    ok(len(lot_btns) == 8, f"lot picker page size 8 (got {len(lot_btns)})")
    ok(len(pager_btns) == 2, "lot picker pagination buttons present")

    # выбрать лот и завершить
    mod._dispatch(_call(f"{mod._P}:pickl:1:0"))
    mod._dispatch(_call(f"{mod._P}:lotsdone"))
    ok(any(t.get("lot_ids") == [1] for t in mod.SETTINGS["targets"]), "lot target created via UI")

    # message is not modified не роняет _dispatch
    tg.bot.raise_not_modified = True
    try:
        mod._dispatch(_call(f"{mod._P}:menu"))
        ok(True, "message is not modified ignored")
    except Exception as e:
        ok(False, "message is not modified ignored", str(e))
    tg.bot.raise_not_modified = False

    # ввод через состояние + удаление сообщения пользователя
    mod._dispatch(_call(f"{mod._P}:gset:step"))
    msg_in = types.SimpleNamespace(
        id=777, text="2,5", chat=types.SimpleNamespace(id=111), from_user=types.SimpleNamespace(id=111)
    )
    mod._on_input(msg_in)
    ok(mod.SETTINGS["default_step"] == 2.5, f"input updated step=2.5 (got {mod.SETTINGS['default_step']})")
    ok((111, 777) in tg.bot.deleted, "user input message cleaned up")

    # работа без Telegram (telegram=None)
    c_notg = FakeCardinal(with_tg=False)
    mod.init_commands(c_notg)
    ok(True, "init_commands safe when telegram=None")

    # BIND_TO_DELETE прибирает хранилище
    mod.BIND_TO_DELETE(c, _call("del"))
    ok(not os.path.exists(mod._CFG_PATH), "BIND_TO_DELETE removed config")

finally:
    os.chdir(old_cwd)
    shutil.rmtree(sandbox, ignore_errors=True)

print(f"\nPASS={PASS} FAIL={FAIL}")
sys.exit(1 if FAIL else 0)
