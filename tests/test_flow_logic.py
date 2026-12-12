"""Логика оформления заказа в условиях реального Telegram: медленный Hex, двойные клики, параллельные апдейты."""
import asyncio
import os

import pytest
from aiogram.methods import AnswerCallbackQuery, EditMessageMedia, SendPhoto
from sqlalchemy import func, select

from app import db, deps
from app.db import Order, Topup
from app.services.pricing import Catalog
from test_handlers_smoke import GROUP, Harness


@pytest.fixture
def h(env):
    deps.catalog = Catalog(deps.hexc)
    deps.hexc.total_nano = 50_000
    return Harness()


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def screen(h):
    """Последний нарисованный экран: (подпись, кнопки)."""
    m = h.session.of(EditMessageMedia)[-1]
    return m.media.caption, callbacks(m.reply_markup)


class SlowHex:
    """Проверка получателя у Hex, которую тест открывает вручную (как реальный медленный ответ)."""

    def __init__(self):
        self.gate = asyncio.Event()
        self.calls: list[str] = []
        self.invalid = {"nobody"}

    async def __call__(self, product, username):
        self.calls.append(username)
        await self.gate.wait()
        return username.lower() not in self.invalid


@pytest.fixture
def slow(h):
    s = SlowHex()
    deps.hexc.check_recipient = s
    return s


async def n_orders():
    async with db.Session() as s:
        return await s.scalar(select(func.count(Order.id)))


# ───────── «Купить для себя»: сразу следующий шаг, не дожидаясь Hex ─────────
async def test_stars_self_goes_to_quantity_step_immediately(h, slow):
    await h.click(100, "stars")
    await h.click(100, "self", username="client_name", settle=False)       # Hex ещё «думает»
    caption, cbs = screen(h)
    assert "[2/3]" in caption and "50" in caption and "100000" in caption  # просит количество звёзд
    assert "self" not in cbs and cbs == ["back"]
    await asyncio.sleep(0)                                                 # дать фоновой проверке стартовать
    assert slow.calls == ["client_name"]

    await h.say(100, "100", settle=False)                                  # можно сразу вводить количество
    assert "[3/3]" in screen(h)[0]

    slow.gate.set(); await h.settle()                                      # проверка прошла: остаёмся на шаге 3
    assert "[3/3]" in screen(h)[0] and "pay:tr" in screen(h)[1]


async def test_premium_self_goes_to_period_choice_immediately(h, slow):
    await h.click(100, "premium")
    await h.click(100, "self", username="client_name", settle=False)
    caption, cbs = screen(h)
    assert "[2/3]" in caption and cbs[:3] == ["prem:3", "prem:6", "prem:12"]   # сразу выбор срока подписки
    await h.click(100, "prem:3", settle=False)
    assert "[3/3]" in screen(h)[0]
    slow.gate.set(); await h.settle()


async def test_typed_username_also_advances_immediately(h, slow):
    await h.click(100, "stars")
    await h.say(100, "durov", settle=False)
    assert "[2/3]" in screen(h)[0]
    slow.gate.set(); await h.settle()
    assert "[2/3]" in screen(h)[0]


# ───────── проверка не прошла: возвращаем на шаг 1 ─────────
async def test_invalid_recipient_bounces_back_to_step_one(h, slow):
    await h.click(100, "stars")
    await h.say(100, "nobody", settle=False)
    assert "[2/3]" in screen(h)[0]                                         # сначала шаг 2
    slow.gate.set(); await h.settle()
    caption, cbs = screen(h)
    assert "[1/3]" in caption and "не найден" in caption and "self" in cbs  # затем возврат с предупреждением
    await h.say(100, "100")                                                # количество уже не принимается как количество
    assert "[1/3]" in screen(h)[0]


async def test_pay_waits_for_recipient_check_and_blocks_invalid_recipient(h, slow):
    await h.click(100, "stars")
    await h.say(100, "nobody", settle=False)
    await h.say(100, "100", settle=False)
    pay = asyncio.create_task(h.click(100, "pay:tr", settle=False))
    await asyncio.sleep(0.05)                                              # обработчик дошёл до ожидания проверки
    assert await n_orders() == 0                                           # пока проверка не закончилась, заказа нет
    slow.gate.set(); await pay; await h.settle()
    assert await n_orders() == 0                                           # получатель неверный: заказ не создан
    assert "не прошёл проверку" in h.session.of(AnswerCallbackQuery)[-1].text
    assert "[1/3]" in screen(h)[0]


async def test_pay_waits_for_slow_check_then_creates_order(h, slow):
    await h.click(100, "stars")
    await h.click(100, "self", username="client_name", settle=False)
    await h.say(100, "100", settle=False)
    pay = asyncio.create_task(h.click(100, "pay:tr", settle=False))
    await asyncio.sleep(0.05)
    assert await n_orders() == 0
    slow.gate.set(); await pay
    assert await n_orders() == 1


async def test_back_during_check_is_not_overridden_by_late_result(h, slow):
    await h.click(100, "stars")
    await h.click(100, "self", username="client_name", settle=False)
    await h.click(100, "back", settle=False)                               # передумал и вернулся на шаг 1
    before = len(h.session.of(EditMessageMedia))
    slow.gate.set(); await h.settle()
    assert len(h.session.of(EditMessageMedia)) == before                   # запоздавший результат экран не трогает
    assert "[1/3]" in screen(h)[0]


async def test_double_click_on_self_checks_recipient_once(h, slow):
    await h.click(100, "stars")
    await asyncio.gather(h.click(100, "self", username="client_name", settle=False),
                         h.click(100, "self", username="client_name", settle=False))
    slow.gate.set(); await h.settle()
    assert slow.calls == ["client_name"]                                   # один запрос к Hex, а не два
    assert "[2/3]" in screen(h)[0]


# ───────── команды работают в любом состоянии ─────────
async def test_start_command_works_inside_username_and_quantity_steps(h):
    await h.click(100, "stars")
    await h.say(100, "/start")
    assert "Добро пожаловать" in h.session.of(SendPhoto)[-1].caption       # меню, а не «некорректный юзернейм»
    await h.say(100, "durov")                                              # состояние сброшено: текст игнорируется
    n = len(h.session.calls)
    await h.say(100, "durov")
    assert len(h.session.calls) == n

    await h.click(100, "stars"); await h.say(100, "durov")
    await h.say(100, "/start")
    assert "Добро пожаловать" in h.session.of(SendPhoto)[-1].caption


async def test_start_command_works_inside_topup_amount_step(h):
    await h.click(100, "balance"); await h.click(100, "topup")
    await h.say(100, "/start")
    assert "Добро пожаловать" in h.session.of(SendPhoto)[-1].caption


# ───────── двойные клики и параллельные апдейты ─────────
async def test_double_click_on_pay_creates_single_order(h):
    await h.click(100, "stars"); await h.click(100, "self", username="client_name"); await h.say(100, "100")
    await asyncio.gather(h.click(100, "pay:tr", settle=False), h.click(100, "pay:tr", settle=False))
    assert await n_orders() == 1


async def test_double_click_on_topup_amount_creates_single_topup(h):
    await h.click(100, "balance"); await h.click(100, "topup")
    await asyncio.gather(h.say(100, "50", settle=False), h.say(100, "60", settle=False))
    async with db.Session() as s:
        assert await s.scalar(select(func.count(Topup.id))) == 1


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL", "").startswith("postgresql"),
                    reason="нужны отдельные соединения БД (в тестовой SQLite одно общее на все сессии)")
async def test_two_screenshots_at_once_create_single_admin_card(h):
    await h.click(100, "stars"); await h.click(100, "self", username="client_name"); await h.say(100, "100")
    await h.click(100, "pay:tr")
    await asyncio.gather(h.say(100, photo=True, settle=False), h.say(100, photo=True, settle=False))
    cards = [c for c in h.session.of(SendPhoto) if c.chat_id == GROUP]
    assert len(cards) == 1
    async with db.Session() as s:
        o = await s.get(Order, 1)
        assert o.proof_attempts == 1 and o.status == "proof_sent"


# ───────── каталог цен не блокирует шаги ─────────
async def test_stale_price_cache_does_not_block_premium_step(env):
    class Hex:
        def __init__(self):
            self.gate = asyncio.Event(); self.gate.set(); self.n = 0; self.price = 1000

        async def products(self):
            self.n += 1
            await self.gate.wait()
            return [{"code": "stars", "unit_wholesale_price_rub": 1.3}, {"code": "premium_3m", "wholesale_price_rub": self.price}]

    hx = Hex()
    cat = Catalog(hx, ttl=0.0)                       # кэш сразу «устаревает»
    assert (await cat.premium_rub(3)) == 1000        # первый запрос: ждём Hex (кэша нет)
    hx.gate.clear(); hx.price = 2000                 # Hex «завис», цена у него уже другая
    got = await asyncio.wait_for(cat.premium_rub(3), timeout=1)   # устаревший кэш отдаётся мгновенно
    assert got == 1000
    hx.gate.set(); await asyncio.sleep(0.05)         # фоновое обновление дошло
    assert (await cat.premium_rub(3)) == 2000


async def test_pay_click_after_recipient_bounce_keeps_the_screen(h, slow):
    """Клик «Оплатить» в тот миг, когда проверка уже вернула клиента на шаг 1: экран не ломаем."""
    await h.click(100, "stars"); await h.say(100, "nobody", settle=False); await h.say(100, "100", settle=False)
    slow.gate.set(); await h.settle()                                      # проверка провалилась, клиент на шаге 1
    await h.click(100, "pay:tr")                                           # запоздавший клик по старой кнопке
    assert "устарела" in h.session.of(AnswerCallbackQuery)[-1].text        # без «Сессия устарела» и без меню
    assert "[1/3]" in screen(h)[0] and await n_orders() == 0


# ───────── «грязный» ввод не вызывает исключений ─────────
@pytest.mark.parametrize("raw", ["nan", "NaN", "Infinity", "-inf", "1e999", "-5", "0", "abc", "5,5,5"])
async def test_topup_amount_garbage_is_rejected_with_hint(h, raw):
    await h.click(100, "balance"); await h.click(100, "topup")
    await h.say(100, raw)                                                  # не должно бросать исключение
    assert "Введите сумму от" in screen(h)[0]
    async with db.Session() as s:
        assert await s.scalar(select(func.count(Topup.id))) == 0


@pytest.mark.parametrize("raw", ["²", "³", "١٢٣", "५०", "5e1", "50.5", "-100", "0", "abc", "49", "100001"])
async def test_stars_quantity_garbage_is_rejected_with_hint(h, raw):
    await h.click(100, "stars"); await h.click(100, "self", username="client_name")
    await h.say(100, raw)                                                  # не должно бросать исключение
    assert "[2/3]" in screen(h)[0] and "Введите целое число" in screen(h)[0]


async def test_stars_quantity_accepts_spaces_and_limits(h):
    await h.click(100, "stars"); await h.click(100, "self", username="client_name")
    await h.say(100, "1 000")
    assert "[3/3]" in screen(h)[0]


async def test_period_click_after_bounce_keeps_the_screen(h, slow):
    await h.click(100, "premium"); await h.say(100, "nobody", settle=False)
    slow.gate.set(); await h.settle()                                      # проверка провалилась, клиент на шаге 1
    await h.click(100, "prem:3")                                           # запоздавший клик по старой кнопке
    assert "устарела" in h.session.of(AnswerCallbackQuery)[-1].text
    assert "[1/3]" in screen(h)[0]


@pytest.mark.parametrize("cmd", ["/rate 1e999", "/rate nan", "/rate -1", "/markup 1e999", "/credit 100 1e999",
                                 "/credit 100 nan", "/credit 100 -5", "/credit abc 5"])
async def test_admin_commands_reject_garbage(h, cmd):
    await h.say(1, cmd, username="admin")                                  # не должно бросать исключение
    from app.services.pricing import get_rate
    async with db.Session() as s:
        assert (await get_rate(s)) < 1000
        from app.db import User
        assert (await s.get(User, 100)).balance_cents == 0
