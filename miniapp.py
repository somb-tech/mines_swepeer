"""Realtime shared Minesweeper Telegram Mini App server."""
import asyncio
import hashlib
import hmac
import json
import os
import random
import time
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import ClientSession, WSMsgType, web
from dotenv import load_dotenv

load_dotenv()

ROWS = COLS = 16
MINES = 40
AUTH_MAX_AGE = 24 * 60 * 60
CHAT_UPDATE_INTERVAL = 5
TOKEN = os.getenv("BOT_TOKEN")
STATIC = Path(__file__).with_name("web")
games: dict[str, dict] = {}
clients: dict[str, set[web.WebSocketResponse]] = {}
chat_update_tasks: dict[str, object] = {}


def new_game():
    board = [[0] * COLS for _ in range(ROWS)]
    positions = set()
    while len(positions) < MINES:
        positions.add((random.randrange(ROWS), random.randrange(COLS)))
    for row, col in positions:
        board[row][col] = -1
    for row in range(ROWS):
        for col in range(COLS):
            if board[row][col] != -1:
                board[row][col] = sum(
                    1 for dr in (-1, 0, 1) for dc in (-1, 0, 1)
                    if (dr or dc) and 0 <= row + dr < ROWS and 0 <= col + dc < COLS
                    and board[row + dr][col + dc] == -1
                )
    return {"board": board, "revealed": [[False] * COLS for _ in range(ROWS)],
            "flags": [[False] * COLS for _ in range(ROWS)], "status": "playing", "last_player": ""}


def verify_init_data(init_data: str):
    if not TOKEN:
        raise ValueError("BOT_TOKEN is not configured")
    values = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = values.pop("hash", "")
    try:
        if abs(time.time() - int(values["auth_date"])) > AUTH_MAX_AGE:
            raise ValueError("Authorization expired")
    except (KeyError, ValueError) as error:
        raise ValueError("Invalid authorization date") from error
    check = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not received_hash or not hmac.compare_digest(expected, received_hash):
        raise ValueError("Invalid Telegram authorization")
    return values


def state(game):
    cells = []
    for row in range(ROWS):
        cells.append(["mine" if game["revealed"][row][col] and game["board"][row][col] == -1
                      else game["board"][row][col] if game["revealed"][row][col]
                      else "flag" if game["flags"][row][col] else None for col in range(COLS)])
    return {"type": "state", "cells": cells, "status": game["status"], "lastPlayer": game["last_player"]}


def chat_snapshot(game):
    symbols = []
    for row in range(ROWS):
        symbols.append("".join(
            "*" if game["revealed"][row][col] and game["board"][row][col] == -1 else
            "." if game["revealed"][row][col] and game["board"][row][col] == 0 else
            str(game["board"][row][col]) if game["revealed"][row][col] else
            "F" if game["flags"][row][col] else "#"
            for col in range(COLS)
        ))
    title = {"won": "Победа", "lost": "Игра окончена"}.get(game["status"], "общий прогресс")
    player = f"\nПоследний ход: {game['last_player']}" if game["last_player"] else ""
    return f"{title}{player}\n#: закрыто · F: флажок · *: мина\n<pre>{chr(10).join(symbols)}</pre>"


async def sync_chat(room):
    """Publish a non-interactive group snapshot, at most once per 5 seconds."""
    game = games[room]
    wait = game.get("last_chat_sync", 0) + CHAT_UPDATE_INTERVAL - time.monotonic()
    if wait > 0:
        await asyncio.sleep(wait)
    chat_id = int(room.removeprefix("game_"))
    payload = {"chat_id": chat_id, "text": chat_snapshot(game), "parse_mode": "HTML"}
    if game.get("chat_message_id"):
        method = "editMessageText"
        payload["message_id"] = game["chat_message_id"]
    else:
        method = "sendMessage"
    async with ClientSession() as session:
        async with session.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=payload) as response:
            result = await response.json()
    if result.get("ok") and method == "sendMessage":
        game["chat_message_id"] = result["result"]["message_id"]
    game["last_chat_sync"] = time.monotonic()
    chat_update_tasks.pop(room, None)


def schedule_chat_sync(room):
    task = chat_update_tasks.get(room)
    if not task or task.done():
        chat_update_tasks[room] = asyncio.create_task(sync_chat(room))


def reveal(game, row, col):
    if game["flags"][row][col] or game["revealed"][row][col]:
        return
    if game["board"][row][col] == -1:
        game["status"] = "lost"
        for r in range(ROWS):
            for c in range(COLS):
                if game["board"][r][c] == -1:
                    game["revealed"][r][c] = True
        return
    stack = [(row, col)]
    while stack:
        r, c = stack.pop()
        if game["revealed"][r][c] or game["flags"][r][c]:
            continue
        game["revealed"][r][c] = True
        if game["board"][r][c] == 0:
            stack.extend((r + dr, c + dc) for dr in (-1, 0, 1) for dc in (-1, 0, 1)
                         if (dr or dc) and 0 <= r + dr < ROWS and 0 <= c + dc < COLS)
    if all(game["revealed"][r][c] for r in range(ROWS) for c in range(COLS) if game["board"][r][c] != -1):
        game["status"] = "won"


async def broadcast(room):
    message = json.dumps(state(games[room]), ensure_ascii=False)
    closed = []
    for ws in clients.get(room, set()):
        if ws.closed:
            closed.append(ws)
        else:
            await ws.send_str(message)
    for ws in closed:
        clients[room].discard(ws)
    schedule_chat_sync(room)


async def websocket(request):
    ws = web.WebSocketResponse(heartbeat=25)
    await ws.prepare(request)
    room = None
    try:
        first = await ws.receive()
        if first.type != WSMsgType.TEXT:
            return ws
        payload = json.loads(first.data)
        auth = verify_init_data(payload.get("initData", ""))
        room = auth.get("start_param")
        if not room or not room.startswith("game_"):
            await ws.send_json({"type": "error", "message": "Open the game using its Telegram link."})
            return ws
        user = json.loads(auth.get("user", "{}"))
        player = user.get("first_name") or "Игрок"
        games.setdefault(room, new_game())
        clients.setdefault(room, set()).add(ws)
        await ws.send_str(json.dumps(state(games[room]), ensure_ascii=False))
        schedule_chat_sync(room)
        async for message in ws:
            if message.type != WSMsgType.TEXT:
                continue
            action = json.loads(message.data)
            game = games[room]
            if action.get("type") == "new":
                games[room] = new_game()
                games[room]["last_player"] = player
            elif game["status"] == "playing":
                row, col = action.get("row"), action.get("col")
                if isinstance(row, int) and isinstance(col, int) and 0 <= row < ROWS and 0 <= col < COLS:
                    game["last_player"] = player
                    if action.get("type") == "flag" and not game["revealed"][row][col]:
                        game["flags"][row][col] = not game["flags"][row][col]
                    elif action.get("type") == "reveal":
                        reveal(game, row, col)
            await broadcast(room)
    except (ValueError, json.JSONDecodeError) as error:
        await ws.send_json({"type": "error", "message": str(error)})
    finally:
        if room:
            clients.get(room, set()).discard(ws)
    return ws


app = web.Application()
app.router.add_get("/ws", websocket)
app.router.add_get("/", lambda request: web.FileResponse(STATIC / "index.html"))
app.router.add_static("/", STATIC, show_index=False)

if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=int(os.getenv("PORT", "8080")))
