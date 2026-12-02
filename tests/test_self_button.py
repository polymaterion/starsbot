"""«Купить для себя»: кнопка исчезает сразу при нажатии, до медленной проверки получателя у Hex."""
import pytest
from aiogram.methods import EditMessageMedia, EditMessageReplyMarkup

from app import deps
from app.services.pricing import Catalog
from test_handlers_smoke import Harness


@pytest.fixture
def h(env):
    deps.catalog = Catalog(deps.hexc)
    return Harness()


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def spy_on_check(h, seen):
    orig = deps.hexc.check_recipient

    async def spy(product, username):
        seen["hidden_before_check"] = any(
            isinstance(c, EditMessageReplyMarkup) and "self" not in callbacks(c.reply_markup) for c in h.session.calls)
        return await orig(product, username)

    deps.hexc.check_recipient = spy


async def test_self_button_is_removed_before_recipient_check(h):
    await h.click(100, "stars")
    assert "self" in callbacks(h.session.of(EditMessageMedia)[-1].reply_markup)   # на шаге 1 кнопка есть
    seen, n = {}, len(h.session.calls)
    spy_on_check(h, seen)

    await h.click(100, "self", username="client_name")

    hide = next(c for c in h.session.calls[n:] if isinstance(c, EditMessageReplyMarkup))
    assert callbacks(hide.reply_markup) == ["back"]                                # осталась только «Назад»
    assert seen["hidden_before_check"] is True                                     # убрана ДО запроса к Hex
    assert "self" not in callbacks(h.session.of(EditMessageMedia)[-1].reply_markup)  # и шаг 2 уже без неё


async def test_self_button_comes_back_if_recipient_check_fails(h):
    await h.click(100, "stars")
    await h.click(100, "self", username="nobody")                                  # FakeHex: «nobody» не существует
    last = h.session.of(EditMessageMedia)[-1]
    assert "self" in callbacks(last.reply_markup)                                  # вернулась, можно ввести другой
    assert "не найден" in last.media.caption


async def test_self_button_also_removed_when_username_is_typed(h):
    await h.click(100, "premium")
    seen, n = {}, len(h.session.calls)
    spy_on_check(h, seen)
    await h.say(100, "durov")
    assert any(isinstance(c, EditMessageReplyMarkup) for c in h.session.calls[n:])
    assert seen["hidden_before_check"] is True


async def test_self_button_removed_in_premium_flow_too(h):
    await h.click(100, "premium")
    seen = {}
    spy_on_check(h, seen)
    await h.click(100, "self", username="client_name")
    assert seen["hidden_before_check"] is True
