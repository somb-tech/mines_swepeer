import asyncio
import math
import os
import random
import time

from aiogram import Bot, Dispatcher, types
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("BOT_TOKEN")
BOT_USERNAME = os.getenv("BOT_USERNAME", "").lstrip("@")
MINI_APP_SHORT_NAME = os.getenv("MINI_APP_SHORT_NAME", "")

ROWS = 16
COLS = 16
MINES_COUNT = 40
# Telegram supports no more than eight inline buttons in one row.
VIEW_SIZE = 8
# Telegram allows roughly one bot update per second in a private chat and
# roughly 20 per minute in a group.
PRIVATE_MESSAGE_UPDATE_INTERVAL = 1.1
GROUP_MESSAGE_UPDATE_INTERVAL = 3.2

bot = Bot(token=TOKEN)
dp = Dispatcher()

# Одна игра на один чат: в группе все участники играют на общем поле.
games = {}
# Время, до которого для чата нельзя редактировать игровое сообщение.
chat_cooldowns = {}


@dp.message(Command("mines"))
async def mini_app_handler(message: types.Message):
    """Send one group-specific Mini App link that everyone can join."""
    if not BOT_USERNAME or not MINI_APP_SHORT_NAME:
        await message.answer("Mini App пока не настроен. Нужны BOT_USERNAME и MINI_APP_SHORT_NAME в .env.")
        return
    room = f"game_{message.chat.id}"
    url = f"https://t.me/{BOT_USERNAME}/{MINI_APP_SHORT_NAME}?startapp={room}"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Открыть общую игру", url=url)
    ]])
    await message.answer("Сапёр 16×16, общее пространство с выводом текущей игры в чат", reply_markup=keyboard)


def create_game():
    board = [[0 for _ in range(COLS)] for _ in range(ROWS)]
    mine_positions = set()

    while len(mine_positions) < MINES_COUNT:
        mine_positions.add((random.randrange(ROWS), random.randrange(COLS)))

    for row, col in mine_positions:
        board[row][col] = -1

    for row in range(ROWS):
        for col in range(COLS):
            if board[row][col] == -1:
                continue

            board[row][col] = sum(
                1
                for dr in (-1, 0, 1)
                for dc in (-1, 0, 1)
                if (dr or dc)
                and 0 <= row + dr < ROWS
                and 0 <= col + dc < COLS
                and board[row + dr][col + dc] == -1
            )

    return {
        "board": board,
        "revealed": [[False for _ in range(COLS)] for _ in range(ROWS)],
        "flags": [[False for _ in range(COLS)] for _ in range(ROWS)],
        "game_over": False,
        "flag_mode": False,
        "view_row": 0,
        "view_col": 0,
    }


def cell_text(game, row, col):
    if game["revealed"][row][col]:
        value = game["board"][row][col]
        return "💣" if value == -1 else ("·" if value == 0 else str(value))
    return "🚩" if game["flags"][row][col] else "⬜"


def make_keyboard(game):
    """Render one 8x8 part of the 16x16 board to fit Telegram limits."""
    keyboard = []
    first_row = game["view_row"]
    first_col = game["view_col"]

    for row in range(first_row, first_row + VIEW_SIZE):
        keyboard.append([
            InlineKeyboardButton(
                text=cell_text(game, row, col),
                callback_data=f"cell:{row}:{col}",
            )
            for col in range(first_col, first_col + VIEW_SIZE)
        ])

    page_row = first_row // VIEW_SIZE + 1
    page_col = first_col // VIEW_SIZE + 1
    keyboard.append([
        InlineKeyboardButton(text="←", callback_data="view:left"),
        InlineKeyboardButton(text=f"Сектор {page_row}:{page_col}", callback_data="noop"),
        InlineKeyboardButton(text="→", callback_data="view:right"),
    ])
    keyboard.append([
        InlineKeyboardButton(text="↑", callback_data="view:up"),
        InlineKeyboardButton(text="↓", callback_data="view:down"),
    ])
    keyboard.append([
        InlineKeyboardButton(text="Флажок", callback_data="flag_mode"),
        InlineKeyboardButton(text="Новая игра", callback_data="new_game"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def reveal_empty_cells(game, row, col):
    board = game["board"]
    revealed = game["revealed"]
    flags = game["flags"]
    stack = [(row, col)]

    while stack:
        current_row, current_col = stack.pop()
        if revealed[current_row][current_col] or flags[current_row][current_col]:
            continue

        revealed[current_row][current_col] = True
        if board[current_row][current_col] != 0:
            continue

        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                if dr == 0 and dc == 0:
                    continue
                next_row, next_col = current_row + dr, current_col + dc
                if 0 <= next_row < ROWS and 0 <= next_col < COLS:
                    if not revealed[next_row][next_col] and not flags[next_row][next_col]:
                        stack.append((next_row, next_col))


def check_win(game):
    return all(
        game["revealed"][row][col]
        for row in range(ROWS)
        for col in range(COLS)
        if game["board"][row][col] != -1
    )


def move_view(game, direction):
    if direction == "left":
        game["view_col"] = max(0, game["view_col"] - VIEW_SIZE)
    elif direction == "right":
        game["view_col"] = min(COLS - VIEW_SIZE, game["view_col"] + VIEW_SIZE)
    elif direction == "up":
        game["view_row"] = max(0, game["view_row"] - VIEW_SIZE)
    elif direction == "down":
        game["view_row"] = min(ROWS - VIEW_SIZE, game["view_row"] + VIEW_SIZE)


async def can_update_game_message(callback, user_id):
    """Prevent rapid edits and honour a rate limit returned by Telegram."""
    now = time.monotonic()
    chat_id = callback.message.chat.id
    remaining = chat_cooldowns.get(chat_id, 0) - now
    if remaining > 0:
        await callback.answer(f"подожди {math.ceil(remaining)} сек")
        return False
    # Reserve the interval before the API call so simultaneous callbacks cannot
    # all pass this check and send several edits at once.
    interval = (
        PRIVATE_MESSAGE_UPDATE_INTERVAL
        if callback.message.chat.type == "private"
        else GROUP_MESSAGE_UPDATE_INTERVAL
    )
    chat_cooldowns[chat_id] = now + interval
    return True


async def update_game_message(callback, user_id, game, text=None):
    """Update the board without letting Flood control crash the bot."""
    try:
        if text is None:
            await callback.message.edit_reply_markup(reply_markup=make_keyboard(game))
        else:
            await callback.message.edit_text(text, reply_markup=make_keyboard(game))
    except TelegramRetryAfter as error:
        retry_after = math.ceil(error.retry_after)
        chat_cooldowns[callback.message.chat.id] = time.monotonic() + retry_after
        await callback.answer(f"Telegram просит подождать {retry_after} сек.")
        return False

    return True


@dp.message(Command("sweeper", "swepeer"))
async def start_handler(message: types.Message):
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="новая игра", callback_data="new_game")
    ]])
    await message.answer(
        "лобро пожаловать в тупую игру, для пидорасов, обновил масшаб на 40 минут игры\n\nполе: 16×16\nмины: 40",
        reply_markup=keyboard,
    )


@dp.callback_query()
async def callback_handler(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    chat_id = callback.message.chat.id

    if callback.data == "new_game":
        if not await can_update_game_message(callback, user_id):
            return
        games[chat_id] = create_game()
        if not await update_game_message(
            callback,
            user_id,
            games[chat_id],
            "сапёр\n\nмины: 40\n\nоткрывай клетки",
        ):
            return
        await callback.answer()
        return

    if chat_id not in games:
        await callback.answer("сначала начни новую игру")
        return

    game = games[chat_id]
    if game["game_over"]:
        await callback.answer("игра закончена, начни новую")
        return

    if callback.data == "noop":
        await callback.answer()
        return

    if callback.data.startswith("view:"):
        if not await can_update_game_message(callback, user_id):
            return
        move_view(game, callback.data.split(":", 1)[1])
        if not await update_game_message(callback, user_id, game):
            return
        await callback.answer()
        return

    if callback.data == "flag_mode":
        game["flag_mode"] = not game["flag_mode"]
        await callback.answer("флажек включён" if game["flag_mode"] else "Флажек выключен")
        return

    if not callback.data.startswith("cell:"):
        await callback.answer()
        return

    _, row, col = callback.data.split(":")
    row, col = int(row), int(col)

    if game["flag_mode"]:
        if not await can_update_game_message(callback, user_id):
            return
        if not game["revealed"][row][col]:
            game["flags"][row][col] = not game["flags"][row][col]
        if not await update_game_message(callback, user_id, game):
            return
        await callback.answer()
        return

    if game["flags"][row][col]:
        await callback.answer("сначала убери флажок")
        return
    if game["revealed"][row][col]:
        await callback.answer()
        return

    if not await can_update_game_message(callback, user_id):
        return

    if game["board"][row][col] == -1:
        game["game_over"] = True
        for mine_row in range(ROWS):
            for mine_col in range(COLS):
                if game["board"][mine_row][mine_col] == -1:
                    game["revealed"][mine_row][mine_col] = True
        if not await update_game_message(callback, user_id, game, "ты подорвался на мине, лох"):
            return
        await callback.answer("лох")
        return

    reveal_empty_cells(game, row, col)
    if check_win(game):
        game["game_over"] = True
        if not await update_game_message(
            callback,
            user_id,
            game,
            "молодец\n\nты нашёл все безопасные клетки, неплохо бойчик",
        ):
            return
        await callback.answer("Победа")
        return

    if not await update_game_message(callback, user_id, game):
        return
    await callback.answer()


async def main():
    print("Бот запущен")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
