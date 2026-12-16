"""Страж: у клиента ВЕЗДЕ премиум-эмодзи. Любой новый эмодзи без ID или эмодзи, который нельзя сделать
премиум-иконкой кнопки, ломает этот тест."""
import re
from string import Formatter

import pytest
from aiogram.types import InlineKeyboardButton

from app import emoji as E
from app import i18n
from app import keyboards as K

# эмодзи (не стрелки, не «‹», не рамки): пиктограммы и символы из блоков Dingbats/Misc Symbols/Technical
EMOJI_RE = re.compile(r"[\U0001F000-\U0001F1E5\U0001F200-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u2300-\u23FF\u2139]\uFE0F?")
TAG_RE = re.compile(r"<tg-emoji[^>]*>.*?</tg-emoji>", re.S)


def bare_emoji(text: str) -> list[str]:
    return EMOJI_RE.findall(TAG_RE.sub("", text))


def sample(value: str) -> str:
    return value.format(**{n: "1" for _, n, _, _ in Formatter().parse(value) if n})


def client_items(lang):
    return {k: v for k, v in i18n._load(lang).items() if not k.startswith("adm.")}


@pytest.mark.parametrize("lang", ["ru", "tk"])
def test_every_emoji_in_client_texts_has_a_premium_id(lang):
    for key, value in client_items(lang).items():
        if key.startswith(("btn.", "lang.name")):
            continue                                            # кнопки проверяются отдельно
        left = bare_emoji(E.apply_text(sample(value)))
        assert not left, f"{lang}:{key} — эмодзи без премиум-ID: {left}"


@pytest.mark.parametrize("lang", ["ru", "tk"])
def test_toast_texts_contain_no_emoji(lang):
    """Всплывающие подсказки (answer) не поддерживают премиум: пусть там не будет эмодзи вовсе."""
    for key, value in client_items(lang).items():
        if key.startswith(("alert.", "ban.alert", "lang.changed")):
            assert not EMOJI_RE.findall(value), f"{lang}:{key} — эмодзи во всплывающем тексте"


@pytest.mark.parametrize("lang", ["ru", "tk"])
def test_every_button_label_becomes_icon_without_leftover_emoji(lang):
    """Иконкой становится только ПЕРВЫЙ эмодзи кнопки; любой другой эмодзи в тексте остался бы обычным."""
    for key, value in client_items(lang).items():
        if not key.startswith(("btn.", "lang.name")):
            continue
        out = E.apply_button(InlineKeyboardButton(text=sample(value), callback_data="x"))
        assert not EMOJI_RE.findall(out.text), f"{lang}:{key} — лишний эмодзи в тексте: {out.text!r}"
        if EMOJI_RE.findall(value):
            assert out.icon_custom_emoji_id, f"{lang}:{key} — эмодзи есть, а иконки нет"


@pytest.mark.parametrize("lang", ["ru", "tk"])
def test_all_client_keyboards_are_fully_premium(lang):
    i18n.use(lang)
    boards = {
        "main": K.main(), "back": K.back(), "step1": K.step1(), "step_back": K.step_back(),
        "periods": K.premium_periods({3: 100, 6: 200, 12: 300}), "pay": K.pay_methods(500),
        "pay_actions": K.pay_actions("o", 1), "proof_ask": K.proof_request("o", 1), "waiting": K.waiting_check(), "balance": K.balance_menu(),
        "profile": K.profile_menu(2), "lang_tab": K.language_menu(), "lang_first": K.language_menu(first=True),
    }
    for name, board in boards.items():
        raw = [x for row in board.inline_keyboard for x in row]
        done = [x for row in E.apply_markup(board).inline_keyboard for x in row]
        for r, d in zip(raw, done):
            if EMOJI_RE.findall(r.text):
                assert d.icon_custom_emoji_id, f"{lang}/{name}: у кнопки {r.text!r} нет премиум-иконки"
            left = EMOJI_RE.findall(d.text)
            assert not left, f"{lang}/{name}: обычный эмодзи в кнопке {d.text!r}: {left}"


def test_selected_language_shows_premium_check_icon():
    i18n.use("ru")
    kb = {b.callback_data: b for row in E.apply_markup(K.language_menu()).inline_keyboard for b in row}
    assert kb["lang:ru"].icon_custom_emoji_id == "5985596818912712352"       # ✅ премиум
    assert kb["lang:tk"].icon_custom_emoji_id is None
