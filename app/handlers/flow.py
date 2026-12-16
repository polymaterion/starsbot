"""Оформление заказа: Stars и Premium (3 шага) + оплата."""
from __future__ import annotations

import asyncio
import logging
import re
import time

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from app import db, deps, keyboards as K, texts as T
from app.config import get_settings
from app.db import User
from app.handlers.menu import show_main
from app.i18n import t
from app.services.hex_client import HexError
from app.services.orders import InsufficientBalance, create_order, open_item, user_lock
from app.services.pricing import PriceUnavailable, make_quote
from app.ui import Ref, draw, render, try_delete

log = logging.getLogger(__name__)
router = Router()
router.message.filter(F.chat.type == "private")

USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,31}$")
PERIODS = (3, 6, 12)


class Buy(StatesGroup):
    username = State()
    quantity = State()
    confirm = State()


def payment_text(kind: str, obj, prefix: str = "") -> str:
    """Экран реквизитов: заказ (kind='order') или пополнение баланса (kind='topup')."""
    ttl = get_settings().payment_ttl_minutes
    if kind == "order":
        return T.requisites(t("req.pay_title", id=obj.id), obj.total_cents, obj.requisite, ttl, prefix)
    return T.requisites(t("req.topup_title", id=obj.id), obj.total_cents, obj.requisite, ttl, prefix) \
        + "\n\n" + t("req.topup_note")


async def show_open_payment(bot, chat_id: int, ref: Ref | None, kind: str, obj) -> None:
    """У клиента уже есть неоплаченный платёж — показываем его вместо нового."""
    cfg = get_settings()
    if obj.status == "proof_sent":
        await render(bot, ref, chat_id, "payment",
                     t("review.screen", id=obj.id), K.waiting_check())
        return
    text = payment_text(kind, obj, prefix=t("req.existing_prefix"))
    await render(bot, ref, chat_id, "payment", text, K.pay_actions("o" if kind == "order" else "t", obj.id))


async def show_step(bot, state: FSMContext, chat_id: int, n: int, note: str = "") -> None:
    d = await state.get_data()
    kind = d["kind"]
    if n == 1:
        await state.set_state(Buy.username)
        prompt = t("step.username.stars" if kind == "stars" else "step.username.premium")
        await draw(bot, state, chat_id, kind,
                   T.step(kind, 1, prompt=prompt, note=note),
                   K.step1())
    elif n == 2 and kind == "stars":
        cfg = get_settings()
        await state.set_state(Buy.quantity)
        await draw(bot, state, chat_id, kind,
                   T.step(kind, 2, d.get("username"), prompt=t("step.quantity", min=cfg.stars_min, max=cfg.stars_max), note=note),
                   K.step_back())
    elif n == 2:
        await state.set_state(Buy.confirm)
        try:
            async with db.Session() as s:
                prices = {m: (await make_quote(s, "premium", months=m)).base_cents for m in PERIODS}
        except (PriceUnavailable, HexError):
            await draw(bot, state, chat_id, kind,
                       T.step(kind, 2, d.get("username"), note=t("warn.prices_unavailable")), K.step_back())
            return
        await draw(bot, state, chat_id, kind,
                   T.step(kind, 2, d.get("username"), prompt=t("step.period"), note=note),
                   K.premium_periods(prices))
    else:
        await state.set_state(Buy.confirm)
        async with db.Session() as s:
            try:
                q = await make_quote(s, kind, stars=d.get("qty"), months=d.get("months"))
            except (PriceUnavailable, HexError):
                await draw(bot, state, chat_id, kind,
                           T.step(kind, 2, d.get("username"), d.get("qty"), d.get("months"),
                                  note=t("warn.prices_unavailable")), K.step_back())
                return
            user = await s.get(User, d["uid"])
        await draw(bot, state, chat_id, "payment",
                   T.payment_methods(kind, d.get("username"), d.get("qty"), d.get("months"), q.base_cents, note),
                   K.pay_methods(user.balance_cents))


@router.callback_query(F.data.in_({"stars", "premium"}))
async def start_flow(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.clear()
    ref = Ref.of(cb.message)
    async with db.Session() as s:
        item = await open_item(s, cb.from_user.id)
    if item:
        await show_open_payment(cb.bot, cb.message.chat.id, ref, *item)
        return
    await state.update_data(kind=cb.data, ref=ref.to_dict(), uid=cb.from_user.id)
    await show_step(cb.bot, state, cb.message.chat.id, 1)


# Проверка получателя у Hex занимает секунды. Клиента на шаге 1 НЕ держим: следующий шаг показывается сразу,
# а проверка идёт параллельно. Если получатель не подошёл, клиент возвращается на шаг 1 с предупреждением.
# uid -> (product, username, task, время запуска)
_checks: dict[int, tuple[str, str, asyncio.Task, float]] = {}
_CHECK_TTL = 300         # секунд: успешный результат проверки переиспользуем 5 минут, потом проверяем заново
_bg: set[asyncio.Task] = set()      # сильные ссылки, чтобы фоновые задачи не собрал GC


async def _verify(product: str, name: str) -> str:
    try:
        return "ok" if await deps.hexc.check_recipient(product, name) else "invalid"
    except HexError:
        return "error"


async def _check_recipient(bot, state: FSMContext, chat_id: int, product: str, name: str) -> str:
    """Проверяет получателя. Если он не подошёл и клиент всё ещё на нём, возвращает на шаг 1 с предупреждением."""
    result = "error"
    try:
        result = await _verify(product, name)
        if (await state.get_data()).get("username") == name:     # клиент не ушёл назад и не сменил получателя
            if result == "ok":
                await state.update_data(recipient_ok=True)
            else:
                await state.update_data(username=None, qty=None, months=None, recipient_ok=None)
                note = t("warn.recipient_not_found", name=T.esc(name)) if result == "invalid" else t("warn.check_failed")
                await show_step(bot, state, chat_id, 1, note)
    except Exception:
        log.exception("recipient check failed")
    return result


def _start_check(bot, state: FSMContext, chat_id: int, uid: int, product: str, name: str) -> asyncio.Task:
    cur = _checks.get(uid)
    if cur and cur[0] == product and cur[1] == name:
        fresh = time.monotonic() - cur[3] < _CHECK_TTL
        if not cur[2].done() or (fresh and not cur[2].cancelled() and cur[2].result() == "ok"):
            return cur[2]          # такая же проверка уже идёт или недавно прошла: второй запрос к Hex не нужен
    task = asyncio.create_task(_check_recipient(bot, state, chat_id, product, name))
    _bg.add(task)
    task.add_done_callback(_bg.discard)
    _checks[uid] = (product, name, task, time.monotonic())
    return task


async def _recipient_ready(cb: CallbackQuery, state: FSMContext, d: dict) -> bool:
    """Заказ создаём только для проверенного получателя; если проверка ещё идёт, ждём её результат."""
    if d.get("recipient_ok"):
        return True
    uid, name = cb.from_user.id, d["username"]
    product = "stars" if d["kind"] == "stars" else "premium_3m"
    entry = _checks.get(uid)
    task = entry[2] if entry and entry[0] == product and entry[1] == name \
        else _start_check(cb.bot, state, cb.message.chat.id, uid, product, name)
    try:
        result = await asyncio.wait_for(asyncio.shield(task), timeout=30)
    except asyncio.TimeoutError:
        result = "error"
    if result == "ok":
        return True
    await cb.answer(t("alert.recipient_failed"), show_alert=True)   # экран уже возвращён на шаг 1 фоновой проверкой
    return False


async def _accept_username(bot, state: FSMContext, chat_id: int, uid: int, name: str) -> None:
    d = await state.get_data()
    if not USERNAME_RE.match(name):
        await show_step(bot, state, chat_id, 1, t("warn.bad_username"))
        return
    product = "stars" if d["kind"] == "stars" else "premium_3m"
    await state.update_data(username=name, recipient_ok=None)
    task = _start_check(bot, state, chat_id, uid, product, name)
    if task.done() and not task.cancelled() and task.result() == "ok":
        await state.update_data(recipient_ok=True)
    await show_step(bot, state, chat_id, 2)          # сразу следующий шаг, не дожидаясь Hex


@router.message(Buy.username, F.text, ~F.text.startswith("/"))
async def got_username(m: Message, state: FSMContext):
    await try_delete(m)
    await _accept_username(m.bot, state, m.chat.id, m.from_user.id, m.text.strip().lstrip("@"))


@router.callback_query(F.data == "self")
async def buy_for_self(cb: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    if not d.get("kind"):
        await cb.answer(t("alert.session_expired"), show_alert=True)
        await show_main(cb.bot, cb.message.chat.id, Ref.of(cb.message))
        return
    if not cb.from_user.username:
        await cb.answer(t("alert.no_username"), show_alert=True)
        return
    await cb.answer()
    await _accept_username(cb.bot, state, cb.message.chat.id, cb.from_user.id, cb.from_user.username)


@router.message(Buy.quantity, F.text, ~F.text.startswith("/"))
async def got_quantity(m: Message, state: FSMContext):
    await try_delete(m)
    cfg = get_settings()
    raw = m.text.strip().replace(" ", "")
    if not (raw.isascii() and raw.isdigit()) or not (cfg.stars_min <= int(raw) <= cfg.stars_max):
        await show_step(m.bot, state, m.chat.id, 2, t("warn.bad_quantity", min=cfg.stars_min, max=cfg.stars_max))
        return
    await state.update_data(qty=int(raw))
    await show_step(m.bot, state, m.chat.id, 3)


@router.callback_query(F.data.startswith("prem:"))
async def pick_period(cb: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    months = int(cb.data.split(":")[1])
    if not d.get("kind"):                                          # состояние потеряно (например, перезапуск бота)
        await cb.answer(t("alert.session_expired"), show_alert=True)
        await show_main(cb.bot, cb.message.chat.id, Ref.of(cb.message))
        return
    if d.get("kind") != "premium" or not d.get("username") or months not in PERIODS:
        await cb.answer(t("alert.stale_button"))                   # старая кнопка или шаг уже изменился
        return
    await cb.answer()
    await state.update_data(months=months)
    await show_step(cb.bot, state, cb.message.chat.id, 3)


@router.callback_query(F.data == "back")
async def back(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    d = await state.get_data()
    if not d.get("kind"):
        await state.clear()
        await show_main(cb.bot, cb.message.chat.id, Ref.of(cb.message))
        return
    if d.get("months") or d.get("qty"):          # шаг 3 -> шаг 2
        await state.update_data(months=None, qty=None)
        await show_step(cb.bot, state, cb.message.chat.id, 2)
    elif d.get("username"):                       # шаг 2 -> шаг 1
        await state.update_data(username=None)
        await show_step(cb.bot, state, cb.message.chat.id, 1)
    else:                                         # шаг 1 -> меню
        await state.clear()
        await show_main(cb.bot, cb.message.chat.id, Ref.of(cb.message))


@router.callback_query(F.data.in_({"pay:tr", "pay:bal"}))
async def pay(cb: CallbackQuery, state: FSMContext):
    async with user_lock(cb.from_user.id):       # двойной клик не создаёт два заказа
        await _pay(cb, state)


async def _pay(cb: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    kind, username = d.get("kind"), d.get("username")
    if not kind:                                                   # состояние потеряно (например, перезапуск бота)
        await cb.answer(t("alert.session_expired"), show_alert=True)
        await state.clear()
        await show_main(cb.bot, cb.message.chat.id, Ref.of(cb.message))
        return
    ready = d.get("qty") if kind == "stars" else d.get("months")   # Stars: нужно количество, Premium: срок
    if not username or not ready:                                  # шаг уже изменился (получатель не подошёл, «Назад»)
        await cb.answer(t("alert.stale_button"))
        return
    if not await _recipient_ready(cb, state, d):
        return
    method = "balance" if cb.data == "pay:bal" else "transfer"
    cfg = get_settings()
    ref = Ref.from_dict(d.get("ref")) or Ref.of(cb.message)
    async with db.Session() as s:
        item = await open_item(s, cb.from_user.id)
        if item:
            await cb.answer()
            await state.clear()
            await show_open_payment(cb.bot, cb.message.chat.id, ref, *item)
            return
        try:
            q = await make_quote(s, kind, stars=d.get("qty"), months=d.get("months"))
        except (PriceUnavailable, HexError):
            await cb.answer(t("alert.prices_unavailable"), show_alert=True)
            return
        try:
            o = await create_order(s, user_id=cb.from_user.id, kind=kind, recipient=username,
                                   stars=d.get("qty"), months=d.get("months"), quote=q, method=method)
        except InsufficientBalance:
            await cb.answer(t("alert.no_funds"), show_alert=True)
            return
    await cb.answer()
    await state.clear()
    if method == "balance":
        await render(cb.bot, ref, cb.message.chat.id, "payment",
                     t("paid.balance", id=o.id, amount=T.money(o.total_cents)), K.waiting_check())
    else:
        shown = await render(cb.bot, ref, cb.message.chat.id, "payment", payment_text("order", o), K.pay_actions("o", o.id))
        await state.update_data(pay_ref=shown.to_dict())       # чтобы после скриншота заменить этот экран на «на проверке»
