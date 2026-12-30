"""Roblox bot: создаёт пустой плейс по .ROBLOSECURITY куки. Webhook-режим для Render."""
import asyncio
import json
import logging
import os
import re

import requests
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
ROBLOSECURITY = os.environ["ROBLOSECURITY"].strip()
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip()
RENDER_EXTERNAL_URL = os.environ["RENDER_EXTERNAL_URL"].rstrip("/")
PORT = int(os.environ.get("PORT", "10000"))

WEBHOOK_PATH = f"/webhook/{WEBHOOK_SECRET}" if WEBHOOK_SECRET else "/webhook"
WEBHOOK_URL = f"{RENDER_EXTERNAL_URL}{WEBHOOK_PATH}"

log = logging.getLogger("rbx")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

EMPTY_PLACE_XML = """<roblox xmlns:xmime="http://www.w3.org/2005/05/xmlmime" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:noNamespaceSchemaLocation="http://www.roblox.com/roblox.xsd" version="4">
\t<Item class="Workspace" referent="RBX0"><Properties><string name="Name">Workspace</string></Properties></Item>
\t<Item class="Players" referent="RBX1"><Properties><string name="Name">Players</string></Properties></Item>
\t<Item class="Lighting" referent="RBX2"><Properties><string name="Name">Lighting</string></Properties></Item>
\t<Item class="ReplicatedFirst" referent="RBX3"><Properties><string name="Name">ReplicatedFirst</string></Properties></Item>
\t<Item class="ReplicatedStorage" referent="RBX4"><Properties><string name="Name">ReplicatedStorage</string></Properties></Item>
\t<Item class="ServerScriptService" referent="RBX5"><Properties><string name="Name">ServerScriptService</string></Properties></Item>
\t<Item class="ServerStorage" referent="RBX6"><Properties><string name="Name">ServerStorage</string></Properties></Item>
\t<Item class="StarterGui" referent="RBX7"><Properties><string name="Name">StarterGui</string></Properties></Item>
\t<Item class="StarterPack" referent="RBX8"><Properties><string name="Name">StarterPack</string></Properties></Item>
\t<Item class="StarterPlayer" referent="RBX9"><Properties><string name="Name">StarterPlayer</string></Properties></Item>
\t<Item class="Teams" referent="RBX10"><Properties><string name="Name">Teams</string></Properties></Item>
\t<Item class="SoundService" referent="RBX11"><Properties><string name="Name">SoundService</string></Properties></Item>
\t<Item class="Chat" referent="RBX12"><Properties><string name="Name">Chat</string></Properties></Item>
</roblox>
"""

PLACE_ASSET_TYPE_ID = 9

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


class RobloxError(RuntimeError):
    pass


class RobloxClient:
    def __init__(self, cookie: str):
        self.s = requests.Session()
        self.s.cookies.set(".ROBLOSECURITY", cookie, domain=".roblox.com", path="/")
        self.s.headers["User-Agent"] = USER_AGENT
        self._csrf: str | None = None

    def csrf(self) -> str:
        if not self._csrf:
            r = self.s.get("https://www.roblox.com/home", timeout=20)
            self._csrf = r.headers.get("x-csrf-token") or r.cookies.get("X-CSRF-TOKEN")
            if not self._csrf:
                raise RobloxError("Roblox не отдал CSRF-токен (куки протухли)")
        return self._csrf

    def whoami(self) -> tuple[int, str]:
        r = self.s.get("https://users.roblox.com/v1/users/authenticated", timeout=20)
        if r.status_code != 200:
            raise RobloxError(f"Куки не приняты: HTTP {r.status_code}")
        d = r.json()
        return int(d["id"]), d["name"]

    def create_place(self, name: str, description: str = "") -> tuple[int, int | None]:
        name = name.strip()[:50] or "Place"
        description = description.strip()[:1000]
        r = self.s.post(
            "https://data.roblox.com/Data/Upload.ashx",
            params={"assetTypeId": PLACE_ASSET_TYPE_ID, "name": name, "description": description},
            data=EMPTY_PLACE_XML.encode("utf-8"),
            headers={"X-CSRF-Token": self.csrf(), "Content-Type": "application/xml"},
            timeout=60,
        )
        if r.status_code >= 400:
            raise RobloxError(f"Upload.ashx HTTP {r.status_code}: {r.text[:200]}")
        place_id = self._parse_asset_id(r.text)
        universe_id = self._universe_of(place_id)
        return place_id, universe_id

    @staticmethod
    def _parse_asset_id(text: str) -> int:
        text = text.strip()
        m = re.fullmatch(r"\d+", text)
        if m:
            return int(m.group(0))
        try:
            j = json.loads(text)
            for key in ("AssetId", "assetId", "id", "Id"):
                if key in j:
                    return int(j[key])
        except (ValueError, TypeError):
            pass
        m = re.search(r"\d{4,}", text)
        if m:
            return int(m.group(0))
        raise RobloxError(f"Не понял ответ Upload.ashx: {text[:200]}")

    def _universe_of(self, place_id: int) -> int | None:
        try:
            r = self.s.get(
                f"https://apis.roblox.com/universes/v1/places/{place_id}/universe",
                timeout=20,
            )
            if r.status_code == 200:
                return r.json().get("universeId")
        except Exception:
            log.warning("не смог узнать universeId для %s", place_id, exc_info=True)
        return None

    def publish(self, place_id: int, universe_id: int | None) -> bool:
        if not universe_id:
            return False
        r = self.s.patch(
            f"https://develop.roblox.com/v1/universes/{universe_id}/places/{place_id}",
            json={"isPublished": True},
            headers={"X-CSRF-Token": self.csrf(), "Content-Type": "application/json"},
            timeout=30,
        )
        return r.status_code < 400


dp = Dispatcher()


def is_owner(m: Message) -> bool:
    return bool(m.from_user and m.from_user.id == OWNER_ID)


@dp.message(Command("start", "help"))
async def cmd_start(m: Message):
    if not is_owner(m):
        return await m.answer("Этот бот только для владельца.")
    await m.answer(
        "Команды:\n"
        "/whoami — проверить куки\n"
        "/create Имя — создать пустой плейс\n"
        "/create Имя | Описание — с описанием\n"
        "Куки: переменная ROBLOSECURITY."
    )


@dp.message(Command("whoami"))
async def cmd_whoami(m: Message):
    if not is_owner(m):
        return
    try:
        uid, name = await asyncio.to_thread(RobloxClient(ROBLOSECURITY).whoami)
        await m.answer(f"Куки рабочие: {name} (id={uid})")
    except Exception as e:
        await m.answer(f"Ошибка: {e}")


@dp.message(Command("create"))
async def cmd_create(m: Message):
    if not is_owner(m):
        return
    arg = (m.text or "").partition(" ")[2].strip()
    if not arg:
        return await m.answer("Формат: /create Имя плейса [| Описание]")
    name, _, desc = arg.partition("|")
    name = name.strip()[:50] or "Place"
    desc = desc.strip()[:1000]

    await m.answer(f"Создаю «{name}»…")
    try:
        client = RobloxClient(ROBLOSECURITY)
        place_id, universe_id = await asyncio.to_thread(client.create_place, name, desc)
    except Exception as e:
        log.exception("create_place")
        return await m.answer(f"Не получилось: {e}")

    published = False
    try:
        published = await asyncio.to_thread(client.publish, place_id, universe_id)
    except Exception as e:
        log.warning("publish failed: %s", e)

    lines = [f"Плейс создан: placeId={place_id}"]
    if universe_id:
        lines.append(f"universeId={universe_id}")
        lines.append(f"https://www.roblox.com/games/{place_id}/")
    lines.append("Опубликован." if published else
                 "Не опубликован — открой и нажми File → Publish to Roblox в Studio.")
    await m.answer("\n".join(lines))


async def health(request: web.Request) -> web.Response:
    return web.Response(text="ok")


async def on_startup(bot: Bot):
    await bot.set_webhook(
        WEBHOOK_URL,
        secret_token=WEBHOOK_SECRET or None,
        allowed_updates=dp.resolve_used_update_types(),
        drop_pending_updates=True,
    )
    log.info("Webhook установлен: %s", WEBHOOK_URL)


async def on_shutdown(bot: Bot):
    await bot.delete_webhook()
    log.info("Webhook удалён")


async def main():
    bot = Bot(BOT_TOKEN)
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/healthz", health)

    handler = SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=WEBHOOK_SECRET or None)
    handler.register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=PORT)
    await site.start()
    log.info("Сервер запущен на порту %s, webhook=%s", PORT, WEBHOOK_URL)

    stop = asyncio.Event()
    try:
        await stop.wait()
    finally:
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
