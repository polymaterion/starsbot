"""Случайная нагрузка с инвариантами: связные сценарии покупки/пополнения + «шум» (лишние нажатия, мусорный ввод,
двойные клики), решения админа, воркер выдачи и случайные сбои Hex. Зёрна фиксированы, прогон детерминирован.

Проверяется: ни одного необработанного исключения; у клиента не больше одного открытого платежа; суммы открытых
платежей уникальны; неудавшийся заказ всегда возвращён; баланс сходится до копейки
(начальный + пополнения + возвраты − оплаты с баланса)."""
import asyncio
import random

import pytest
from sqlalchemy import select

from app import db, deps
from app.db import Order, Topup, User
from app.services import fulfillment
from app.services.hex_client import HexError
from app.services.pricing import Catalog
from test_handlers_smoke import GROUP, Harness

CLICKS = ["stars", "premium", "self", "back", "menu", "prem:3", "prem:6", "prem:12", "pay:tr", "pay:bal", "balance",
          "topup", "profile", "history", "lang", "lang:tk", "lang:ru", "langs:tk", "cancel:o:1", "cancel:t:1", "noop:x",
          "prem:99", "lang:xx", "paid:o:1", "paid:t:1", "pback:o:1", "pback:t:1", "paid:o:2", "cancel:o:3"]
TEXTS = ["durov", "nobody", "100", "50", "1 000", "abc", "/start", "12.5", "5", "²", "@kabul", "/help", "a" * 40,
         "<b>x</b>", "99999999", "nan"]
ADMIN = ["adm:ok:o:1", "adm:no:o:1", "adm:ok:t:1", "adm:no:t:1", "adm:ok:o:2", "adm:no:o:2", "pr:ok:1", "pr:no:1", "adm:zzz:o:1"]
OPEN = ("awaiting_payment", "proof_sent")


@pytest.mark.parametrize("seed", range(12))
async def test_random_sessions_keep_invariants(env, seed):
    rnd = random.Random(seed)
    hx, _ = env
    hx.total_nano = 50_000
    orig_check = hx.check_recipient

    async def flaky_check(product, username):
        await asyncio.sleep(rnd.choice([0, 0, 0.001]))
        if rnd.random() < 0.1:
            raise HexError(503, None, "boom")
        return await orig_check(product, username)

    hx.check_recipient = flaky_check
    deps.catalog = Catalog(hx)
    init = {100: rnd.choice([0, 5000, 10 ** 6]), 101: rnd.choice([0, 5000, 10 ** 6])}
    async with db.Session() as s:
        (await s.get(User, 100)).balance_cents = init[100]
        s.add(User(id=101, username="user101", balance_cents=init[101]))
        await s.commit()
    h = Harness(premium=rnd.random() < 0.5)
    errors: list[str] = []

    async def act(coro, label):
        try:
            await asyncio.wait_for(coro, 10)
        except Exception as e:                                           # noqa: BLE001 — собираем всё
            errors.append(f"{label}: {e!r}")

    async def noise(uid, un):
        r = rnd.random()
        if r < 0.5:
            c = rnd.choice(CLICKS); await act(h.click(uid, c, username=un, settle=rnd.random() < 0.6), f"{uid} click {c}")
        elif r < 0.8:
            x = rnd.choice(TEXTS); await act(h.say(uid, x, username=un, settle=rnd.random() < 0.6), f"{uid} say {x!r}")
        else:
            await act(h.say(uid, photo=True, username=un, settle=rnd.random() < 0.6), f"{uid} photo")

    def scenario(uid, un):
        def c(d): return (lambda: h.click(uid, d, username=un, settle=rnd.random() < 0.7), f"{uid} click {d}")
        def sy(x): return (lambda: h.say(uid, x, username=un, settle=rnd.random() < 0.7), f"{uid} say {x!r}")
        def adm(d): return (lambda: h.click(1, d, chat_id=GROUP, username="admin"), f"admin {d}")
        photo = (lambda: h.say(uid, photo=True, username=un), f"{uid} photo")
        who = rnd.choice([c("self"), sy("durov"), sy("nobody"), sy("kabulbeg")])
        pay = c(rnd.choice(["pay:tr", "pay:tr", "pay:bal"]))
        verdict, oid = rnd.choice(["ok", "ok", "no"]), rnd.choice([1, 2, 3])
        k = rnd.random()
        if k < 0.4:
            return [c("stars"), who, sy(rnd.choice(["50", "100", "1 000", "7"])), pay, photo, adm(f"adm:{verdict}:o:{oid}")]
        if k < 0.7:
            return [c("premium"), who, c(rnd.choice(["prem:3", "prem:6", "prem:12"])), pay, photo, adm(f"adm:{verdict}:o:{oid}")]
        return [c("balance"), c("topup"), sy(rnd.choice(["50", "10", "5", "2000.5"])), photo, adm(f"adm:{verdict}:t:{rnd.choice([1, 2])}")]

    done = 0
    while done < 70:
        uid = rnd.choice([100, 100, 101]); un = f"user{uid}"; r = rnd.random()
        if r < 0.6:
            for fn, label in scenario(uid, un):
                if rnd.random() < 0.25:
                    await noise(uid, un)
                await act(fn(), label); done += 1
        elif r < 0.78:
            await noise(uid, un); done += 1
        elif r < 0.84:
            c = rnd.choice(ADMIN)
            await act(h.click(1, c, chat_id=GROUP if c.startswith("adm") else 1, username="admin"), f"admin {c}"); done += 1
        else:                                                            # воркер выдачи при случайных сбоях Hex
            hx.balance_nano = rnd.choice([0, 10 ** 9, 10 ** 9])
            hx.total_nano = rnd.choice([50_000, 50_000, 5_000_000])
            hx.create_error = rnd.choice([None, None, HexError(409, "out_of_stock", "x"), HexError(503, None, "x")])
            hx.pay_error = rnd.choice([None, None, HexError(402, "insufficient_funds", "x")])
            hx.next_status = rnd.choice(["delivered", "delivered", "failed", "cancelled", "rejected", "processing"])
            async with db.Session() as s:
                ids = (await s.scalars(select(Order.id))).all()
            for _ in range(2):
                for oid in ids:
                    await act(fulfillment.process_order(h.bot, oid), f"worker {oid}")
            await act(fulfillment.expire_unpaid(h.bot), "expire"); done += 1
    await h.settle()

    assert not errors, "необработанные исключения:\n" + "\n".join(errors[:5])
    async with db.Session() as s:
        orders = (await s.scalars(select(Order))).all()
        topups = (await s.scalars(select(Topup))).all()
        for uid in (100, 101):
            open_items = [o for o in orders if o.user_id == uid and o.status in OPEN] + \
                         [t for t in topups if t.user_id == uid and t.status in OPEN]
            assert len(open_items) <= 1, f"user {uid}: открытых платежей {len(open_items)}"
            credited = sum(t.total_cents for t in topups if t.user_id == uid and t.status == "credited")
            refunded = sum(o.total_cents for o in orders if o.user_id == uid and o.refunded)
            spent = sum(o.base_cents for o in orders if o.user_id == uid and o.pay_method == "balance")
            balance = (await s.get(User, uid)).balance_cents
            assert balance == init[uid] + credited + refunded - spent, f"user {uid}: баланс не сходится"
            assert balance >= 0
        totals = [o.total_cents for o in orders if o.status in OPEN and o.pay_method == "transfer"] + \
                 [t.total_cents for t in topups if t.status in OPEN]
        assert len(totals) == len(set(totals)), "суммы открытых платежей повторяются"
        for o in orders:
            assert (o.status == "failed") == bool(o.refunded), f"order {o.id}: статус {o.status}, refunded={o.refunded}"
