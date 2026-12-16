"""Экраны оплаты: реквизиты отдельной строкой, кнопки «Отмена»/«Я оплатил», запрос скриншота, экран отмены."""
import pytest
from aiogram.methods import AnswerCallbackQuery, EditMessageMedia, SendMessage, SendPhoto
from sqlalchemy import select

from app import db, deps, i18n
from app.db import Order, Topup, User
from app.services.pricing import Catalog
from test_handlers_smoke import GROUP, Harness

ADMIN = 1


@pytest.fixture
def h(env):
    deps.catalog = Catalog(deps.hexc)
    return Harness()


def buttons(markup):
    return [[b.callback_data for b in row] for row in markup.inline_keyboard]


def last_edit(h):
    m = h.session.of(EditMessageMedia)[-1]
    return m.media.caption, buttons(m.reply_markup)


async def to_requisites(h, uid=100, username="client_name"):
    await h.click(uid, "stars", username=username); await h.click(uid, "self", username=username)
    await h.say(uid, "100", username=username); await h.click(uid, "pay:tr", username=username)


# ───────── строка с реквизитами ─────────
async def test_requisites_line_is_separate_in_russian(h):
    await to_requisites(h)
    caption, kb = last_edit(h)
    lines = caption.split("\n")
    i = next(k for k, l in enumerate(lines) if l.startswith("Переведите"))
    assert lines[i - 2] == "💳 <b>Оплата заказа #1</b>" and lines[i - 1] == ""      # заголовок, пустая строка, затем строка перевода
    assert lines[i].startswith("Переведите <b>") and " TMT</b> на номер <code>9936100000" in lines[i]
    assert lines[i + 1] == "" and "до копейки" in lines[i + 2]                        # и снова отдельный абзац
    assert "скриншот" not in caption                                                  # просьба о скриншоте теперь на кнопке «Я оплатил»


async def test_requisites_line_in_turkmen(h):
    async with db.Session() as s:
        (await s.get(User, 100)).lang = "tk"; await s.commit()
    await to_requisites(h)
    line = next(l for l in last_edit(h)[0].split("\n") if "belgä" in l)
    assert line.startswith("<code>9936100000") and line.endswith("TMT</b> geçiriň") and "</code> belgä <b>" in line


async def test_requisites_buttons_are_cancel_and_paid(h):
    await to_requisites(h)
    assert last_edit(h)[1] == [["cancel:o:1", "paid:o:1"]]
    texts = [b.text for row in h.session.of(EditMessageMedia)[-1].reply_markup.inline_keyboard for b in row]
    assert texts == ["❌ Отмена", "✅ Я оплатил"]


# ───────── «Я оплатил» → запрос скриншота ─────────
async def test_paid_button_asks_for_screenshot_then_review_replaces_the_screen(h):
    await to_requisites(h)
    await h.click(100, "paid:o:1")
    caption, kb = last_edit(h)
    assert "Отправьте скриншот перевода" in caption and "Сумма: <b>" in caption and "Номер: <code>9936100000" in caption
    assert kb == [["cancel:o:1"], ["pback:o:1"]]

    await h.say(100, photo=True)
    cards = [c for c in h.session.of(SendPhoto) if c.chat_id == GROUP]
    assert len(cards) == 1 and "Платёж по заказу #1" in cards[0].caption             # карточка ушла админам
    caption, kb = last_edit(h)
    assert "на проверке" in caption and kb == [["menu"]]                              # экран запроса стал «на проверке»
    assert not any("Скриншот получен" in (getattr(c, "text", "") or "") for c in h.session.of(SendMessage))


async def test_screenshot_is_accepted_without_pressing_paid(h):
    await to_requisites(h)
    await h.say(100, photo=True)                                                     # сразу фото, без «Я оплатил»
    assert len([c for c in h.session.of(SendPhoto) if c.chat_id == GROUP]) == 1
    assert "на проверке" in last_edit(h)[0]
    async with db.Session() as s:
        assert (await s.get(Order, 1)).status == "proof_sent"


async def test_screenshot_after_bot_lost_state_gets_a_plain_confirmation(h):
    await to_requisites(h)
    h.dp.storage.storage.clear()                      # состояние диалога потеряно (например, перезапуск бота)
    await h.say(100, photo=True)
    assert len([c for c in h.session.of(SendPhoto) if c.chat_id == GROUP]) == 1
    assert any("Скриншот получен" in (c.text or "") for c in h.session.of(SendMessage) if c.chat_id == 100)


async def test_back_from_screenshot_request_returns_to_requisites_without_warning_prefix(h):
    await to_requisites(h)
    await h.click(100, "paid:o:1"); await h.click(100, "pback:o:1")
    caption, kb = last_edit(h)
    assert "Оплата заказа #1" in caption and "уже есть неоплаченный" not in caption
    assert kb == [["cancel:o:1", "paid:o:1"]]


# ───────── отмена: отдельный экран ─────────
async def test_cancel_shows_only_the_cancel_screen_not_the_main_menu(h):
    await to_requisites(h)
    await h.click(100, "cancel:o:1")
    caption, kb = last_edit(h)
    assert caption == "🚫 <b>Платёж отменён.</b>\nМожно оформить новый заказ."
    assert "Добро пожаловать" not in caption and kb == [["menu"]]
    async with db.Session() as s:
        assert (await s.get(Order, 1)).status == "cancelled"


async def test_cancel_from_screenshot_request_works(h):
    await to_requisites(h)
    await h.click(100, "paid:o:1"); await h.click(100, "cancel:o:1")
    assert "Платёж отменён" in last_edit(h)[0]


async def test_cancel_screen_in_turkmen(h):
    async with db.Session() as s:
        (await s.get(User, 100)).lang = "tk"; await s.commit()
    await to_requisites(h)
    await h.click(100, "cancel:o:1")
    assert last_edit(h)[0] == "🚫 <b>Töleg ýatyryldy.</b>\nTäze sargyt berip bilersiňiz."


# ───────── отклонение: можно сразу повторить ─────────
async def test_rejected_payment_offers_cancel_and_paid_buttons_in_recipient_language(h):
    async with db.Session() as s:
        (await s.get(User, 100)).lang = "tk"; await s.commit()
    await to_requisites(h)
    await h.say(100, photo=True)
    await h.click(ADMIN, "adm:no:o:1", chat_id=GROUP, username="admin")
    note = [c for c in h.session.of(SendMessage) if c.chat_id == 100][-1]
    assert "tassyklanmady" in note.text                                              # текст на языке клиента
    assert buttons(note.reply_markup) == [["cancel:o:1", "paid:o:1"]]
    assert [b.text for b in note.reply_markup.inline_keyboard[0]] == ["❌ Ýatyrmak", "✅ Töledim"]

    await h.click(100, "paid:o:1", photo_msg=False)                                   # «Töledim» → снова просит скриншот
    assert "skrinşotyny" in h.session.of(SendPhoto)[-1].caption
    await h.say(100, photo=True)
    async with db.Session() as s:
        o = await s.get(Order, 1)
        assert o.status == "proof_sent" and o.proof_attempts == 2


async def test_final_rejection_has_no_payment_buttons(h):
    await to_requisites(h)
    for _ in range(3):
        await h.say(100, photo=True)
        await h.click(ADMIN, "adm:no:o:1", chat_id=GROUP, username="admin")
    note = [c for c in h.session.of(SendMessage) if c.chat_id == 100][-1]
    assert "попытки закончились" in note.text and note.reply_markup is None


# ───────── кнопка «Я оплатил» защищена ─────────
async def test_paid_button_rejects_foreign_cancelled_and_missing_payments(h):
    await to_requisites(h)
    await h.click(101, "paid:o:1", username="stranger")                               # чужой платёж
    assert "устарела" in h.session.of(AnswerCallbackQuery)[-1].text
    await h.click(100, "paid:o:99")                                                   # несуществующий
    assert "устарела" in h.session.of(AnswerCallbackQuery)[-1].text
    await h.click(100, "cancel:o:1"); await h.click(100, "paid:o:1")                  # отменённый
    assert "устарела" in h.session.of(AnswerCallbackQuery)[-1].text
    await h.click(100, "pback:o:1")
    assert "устарела" in h.session.of(AnswerCallbackQuery)[-1].text


async def test_paid_button_on_payment_already_under_review_shows_review_screen(h):
    await to_requisites(h)
    await h.say(100, photo=True)
    await h.click(100, "paid:o:1")
    assert "на проверке" in last_edit(h)[0]
    async with db.Session() as s:
        assert (await s.get(Order, 1)).proof_attempts == 1


# ───────── пополнение баланса: те же кнопки ─────────
async def test_topup_requisites_use_the_same_buttons_and_flow(h):
    await h.click(100, "balance"); await h.click(100, "topup"); await h.say(100, "50")
    caption, kb = last_edit(h)
    assert "Пополнение баланса #1" in caption and " TMT</b> на номер <code>" in caption
    assert kb == [["cancel:t:1", "paid:t:1"]]
    await h.click(100, "paid:t:1")
    assert "Отправьте скриншот" in last_edit(h)[0]
    await h.say(100, photo=True)
    assert "на проверке" in last_edit(h)[0]
    await h.click(ADMIN, "adm:ok:t:1", chat_id=GROUP, username="admin")
    async with db.Session() as s:
        assert (await s.get(Topup, 1)).status == "credited"
