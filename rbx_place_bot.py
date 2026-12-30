"""Roblox bot: логин по username/password → .ROBLOSECURITY, создание пустого плейса.

Установка:
    pip install aiogram==3.13.0 aiohttp==3.10.10 requests==2.32.3

Переменные окружения:
    BOT_TOKEN          — токен бота от @BotFather
    OWNER_ID           — ваш Telegram ID
    ROBLOSECURITY      — (опционально) готовый cookie из браузера
    RUCAPTCHA_KEY      — (опционально) ключ rucaptcha.com для капчи
    TWOCAPTCHA_KEY     — (опционально) ключ 2captcha.com для капчи
    WEBHOOK_SECRET     — секрет для webhook (опционально)
    RENDER_EXTERNAL_URL — Render подставит сам (Web Service)

Запуск:
    python rbx_place_bot.py
"""
import asyncio
import base64
import json
import logging
import os
import re
import time

import requests
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

# ─────── env ───────
BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
ROBLOSECURITY_ENV = os.environ.get("ROBLOSECURITY", "").strip()
RUCAPTCHA_KEY = os.environ.get("RUCAPTCHA_KEY", "").strip()
TWOCAPTCHA_KEY = os.environ.get("TWOCAPTCHA_KEY", "").strip()
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip()
RENDER_EXTERNAL_URL = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
PORT = int(os.environ.get("PORT") or "10000")
WEBHOOK_MODE = bool(RENDER_EXTERNAL_URL)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("rbx")

# ─────── текущее состояние: cookie в памяти ───────
current = {"cookie": ROBLOSECURITY_ENV, "source": "env" if ROBLOSECURITY_ENV else "none"}

# ─────── константы ───────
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
LOGIN_URL = "https://auth.roblox.com/v2/login"
DEFAULT_CAPTCHA_PUBLIC_KEY = "476068BF-9607-4799-B53D-966BE98E2B81"


class RobloxError(RuntimeError):
    pass


# ─────── Roblox client ───────
class RobloxClient:
    def __init__(self, cookie: str):
        self.s = requests.Session()
        self.s.cookies.set(".ROBLOSECURITY", cookie, domain=".roblox.com", path="/")
        self.s.headers["User-Agent"] = USER_AGENT
        self._csrf: str | None = None

    def csrf(self) -> str:
        """Получает CSRF-токен через auth.roblox.com/v2/logout.

        Roblox отдаёт x-csrf-token в заголовке ответа на первый POST без токена
        (обычно это 403). www.roblox.com/home для этого не подходит.
        """
        if not self._csrf:
            token = None
            last_headers: dict = {}
            last_status = 0

            for url, kwargs in (
                ("https://auth.roblox.com/v2/logout", {}),
                ("https://auth.roblox.com/v1/authentication-ticket/", {}),
                ("https://www.roblox.com/home", {}),
            ):
                try:
                    r = self.s.post(url, timeout=20, **kwargs)
                except Exception as e:
                    log.warning("CSRF запрос на %s упал: %s", url, e)
                    continue
                token = r.headers.get("x-csrf-token") or r.headers.get("X-CSRF-Token")
                last_headers = dict(r.headers)
                last_status = r.status_code
                if token:
                    log.info("CSRF получен через %s (status=%s)", url, r.status_code)
                    break

            if not token:
                raise RobloxError(
                    f"Roblox не отдал CSRF. Последний HTTP {last_status}, "
                    f"заголовки: {json.dumps(last_headers, ensure_ascii=False)[:400]}"
                )
            self._csrf = token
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
        if r.status_code == 403:
            # CSRF мог протухнуть между whoami и create_place — обновляем и повторяем один раз
            self._csrf = None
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
        return place_id, self._universe_of(place_id)

    @staticmethod
    def _parse_asset_id(text: str) -> int:
        text = text.strip()
        m = re.fullmatch(r"\d+", text)
        if m:
            return int(m.group(0))
        try:
            j = json.loads(text)
            for k in ("AssetId", "assetId", "id", "Id"):
                if k in j:
                    return int(j[k])
        except (ValueError, TypeError):
            pass
        m = re.search(r"\d{4,}", text)
        if m:
            return int(m.group(0))
        raise RobloxError(f"Не понял Upload.ashx: {text[:200]}")

    def _universe_of(self, place_id: int) -> int | None:
        try:
            r = self.s.get(
                f"https://apis.roblox.com/universes/v1/places/{place_id}/universe",
                timeout=20,
            )
            if r.status_code == 200:
                return r.json().get("universeId")
        except Exception:
            log.warning("universeId не получен для %s", place_id, exc_info=True)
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
        if r.status_code == 403:
            self._csrf = None
            r = self.s.patch(
                f"https://develop.roblox.com/v1/universes/{universe_id}/places/{place_id}",
                json={"isPublished": True},
                headers={"X-CSRF-Token": self.csrf(), "Content-Type": "application/json"},
                timeout=30,
            )
        return r.status_code < 400


# ─────── login + captcha ───────
def _extract_cookie(session: requests.Session) -> str:
    for c in session.cookies:
        if c.name == ".ROBLOSECURITY":
            return c.value
    raise RobloxError("Roblox не выдал .ROBLOSECURITY")


def _safe_json(r: requests.Response) -> dict:
    try:
        return r.json()
    except (ValueError, TypeError):
        return {"raw": r.text[:300]}


def _parse_challenge_headers(response: requests.Response) -> dict | None:
    """Извлекает данные challenge из HTTP-заголовков ответа Roblox."""
    challenge_id = response.headers.get("rblx-challenge-id")
    challenge_type = response.headers.get("rblx-challenge-type")
    metadata_b64 = response.headers.get("rblx-challenge-metadata")

    if not challenge_id and not metadata_b64:
        return None

    metadata: dict = {}
    if metadata_b64:
        try:
            decoded = base64.b64decode(metadata_b64).decode("utf-8", errors="replace")
            metadata = json.loads(decoded)
        except Exception as e:
            log.warning("Не удалось декодировать rblx-challenge-metadata: %s (raw=%s)",
                        e, metadata_b64[:100])

    public_key = metadata.get("captchaPublicKey") or DEFAULT_CAPTCHA_PUBLIC_KEY
    return {
        "challenge_id": challenge_id,
        "challenge_type": challenge_type,
        "unified_captcha_id": metadata.get("unifiedCaptchaId"),
        "data_blob": metadata.get("dataBlob"),
        "public_key": public_key,
        "raw_metadata": metadata,
    }


def _solve_captcha_sync(public_key: str, api_key: str, provider: str,
                        challenge_id: str | None = None,
                        unified_captcha_id: str | None = None) -> str:
    if provider == "rucaptcha":
        base = "https://rucaptcha.com"
    elif provider == "2captcha":
        base = "https://2captcha.com"
    else:
        raise RobloxError(f"Неизвестный провайдер капчи: {provider}")

    data = {
        "key": api_key,
        "method": "funcaptcha",
        "publickey": public_key,
        "pageurl": "https://www.roblox.com/login",
        "surl": "https://roblox-api.arkoselabs.com",
        "json": 1,
    }
    if unified_captcha_id:
        data["data"] = json.dumps({"unifiedCaptchaId": unified_captcha_id})
    elif challenge_id:
        data["data"] = json.dumps({"challengeId": challenge_id})

    r = requests.post(f"{base}/in.php", data=data, timeout=30)
    resp = r.json()
    if resp.get("status") != 1:
        raise RobloxError(f"{provider}: {resp.get('request', resp)}")
    task_id = resp["request"]
    log.info("captcha task %s отправлен в %s (unified=%s)", task_id, provider, unified_captcha_id)

    for _ in range(60):
        time.sleep(5)
        r = requests.get(f"{base}/res.php", params={
            "key": api_key, "action": "get", "id": task_id, "json": 1,
        }, timeout=30)
        resp = r.json()
        if resp.get("status") == 1:
            log.info("captcha task %s решён", task_id)
            return resp["request"]
        if resp.get("request") != "CAPCHA_NOT_READY":
            raise RobloxError(f"{provider}: {resp.get('request', resp)}")
    raise RobloxError(f"{provider}: таймаут 5 минут")


def _continue_challenge(session: requests.Session, csrf: str,
                         challenge_id: str, challenge_type: str,
                         unified_captcha_id: str | None, token: str) -> None:
    metadata = {"captchaToken": token, "actionType": "Login"}
    if unified_captcha_id:
        metadata["unifiedCaptchaId"] = unified_captcha_id

    try:
        r = session.post(
            "https://apis.roblox.com/challenge/v1/continue",
            json={
                "challengeId": challenge_id,
                "challengeType": challenge_type or "captcha",
                "challengeMetadata": json.dumps(metadata),
            },
            headers={"X-CSRF-Token": csrf, "Content-Type": "application/json"},
            timeout=20,
        )
        log.info("challenge/continue status=%s body=%s", r.status_code, r.text[:200])
    except Exception as e:
        log.warning("challenge/continue failed: %s", e)


def roblox_login_sync(username: str, password: str, api_key: str, provider: str) -> str:
    """Sync-логин. Возвращает .ROBLOSECURITY куки."""
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT

    # 1. CSRF — через auth.roblox.com/v2/logout
    r = s.post("https://auth.roblox.com/v2/logout", timeout=20)
    csrf = r.headers.get("x-csrf-token") or r.headers.get("X-CSRF-Token")
    if not csrf:
        r = s.post("https://auth.roblox.com/v1/authentication-ticket/", timeout=20)
        csrf = r.headers.get("x-csrf-token") or r.headers.get("X-CSRF-Token")
    if not csrf:
        raise RobloxError(
            f"CSRF не получен. HTTP {r.status_code}, "
            f"headers: {json.dumps(dict(r.headers), ensure_ascii=False)[:300]}"
        )

    # 2. Первая попытка логина
    payload = {"ctype": "Username", "cvalue": username, "password": password}
    r = s.post(LOGIN_URL, json=payload, headers={"X-CSRF-Token": csrf}, timeout=20)

    if r.status_code == 200:
        return _extract_cookie(s)

    # 3. Парсим challenge из заголовков
    challenge = _parse_challenge_headers(r)
    if not challenge:
        body = _safe_json(r)
        msg = "; ".join(str(e.get("message", e)) for e in body.get("errors", [])) or f"HTTP {r.status_code}"
        raise RobloxError(f"Логин не удался: {msg}\nОтвет: {json.dumps(body, ensure_ascii=False)[:400]}")

    log.info(
        "Challenge из заголовков: id=%s type=%s unified=%s public_key=%s",
        challenge["challenge_id"], challenge["challenge_type"],
        challenge["unified_captcha_id"], (challenge["public_key"] or "")[:30],
    )

    if not challenge["challenge_id"]:
        raise RobloxError("Roblox требует challenge, но не отдал rblx-challenge-id в заголовках")

    if not api_key:
        raise RobloxError("Нужна капча. Задай RUCAPTCHA_KEY или TWOCAPTCHA_KEY в env.")

    # 4. Решаем капчу
    log.info("Решаю капчу через %s…", provider)
    token = _solve_captcha_sync(
        challenge["public_key"], api_key, provider,
        challenge_id=challenge["challenge_id"],
        unified_captcha_id=challenge["unified_captcha_id"],
    )

    # 5. Отправляем решение на challenge/v1/continue
    _continue_challenge(
        s, csrf,
        challenge["challenge_id"],
        challenge["challenge_type"] or "captcha",
        challenge["unified_captcha_id"],
        token,
    )

    # 6. Повтор логина с токеном
    payload.update({
        "captchaToken": token,
        "captchaProvider": "PROVIDER_ARKOSE_LABS",
        "challengeId": challenge["challenge_id"],
    })
    if challenge["unified_captcha_id"]:
        payload["unifiedCaptchaId"] = challenge["unified_captcha_id"]

    r = s.post(LOGIN_URL, json=payload, headers={"X-CSRF-Token": csrf}, timeout=20)

    if r.status_code == 200:
        return _extract_cookie(s)

    challenge2 = _parse_challenge_headers(r)
    body = _safe_json(r)
    if challenge2:
        log.warning("Второй challenge после капчи: id=%s", challenge2["challenge_id"])
        raise RobloxError(
            "Логин с капчей не удался: Roblox требует ещё один challenge "
            f"(id={challenge2['challenge_id']}). Ответ: {json.dumps(body, ensure_ascii=False)[:300]}"
        )
    msg = "; ".join(str(e.get("message", e)) for e in body.get("errors", [])) or f"HTTP {r.status_code}"
    raise RobloxError(f"Логин с капчей не удался: {msg}\nОтвет: {json.dumps(body, ensure_ascii=False)[:400]}")


async def roblox_login(username: str, password: str) -> str:
    if RUCAPTCHA_KEY:
        api_key, provider = RUCAPTCHA_KEY, "rucaptcha"
    elif TWOCAPTCHA_KEY:
        api_key, provider = TWOCAPTCHA_KEY, "2captcha"
    else:
        api_key, provider = "", ""
    return await asyncio.to_thread(roblox_login_sync, username, password, api_key, provider)


# ─────── telegram bot ───────
dp = Dispatcher()


def is_owner(m: Message) -> bool:
    return bool(m.from_user and m.from_user.id == OWNER_ID)


def _cookie_or_err() -> str:
    c = current["cookie"]
    if not c:
        raise RobloxError("Нет куки. Сделайте /login или задайте ROBLOSECURITY в env.")
    return c


@dp.message(Command("start", "help"))
async def cmd_start(m: Message):
    if not is_owner(m):
        return await m.answer("Этот бот только для владельца.")
    await m.answer(
        "Команды:\n"
        "/whoami — проверить текущую куки\n"
        "/login user:pass — войти по логину/паролю, получить .ROBLOSECURITY\n"
        "/logout — сбросить на куки из env\n"
        "/create Имя — создать пустой плейс\n"
        "/create Имя | Описание — с описанием\n"
        "\nКапча: если Roblox её требует, задайте RUCAPTCHA_KEY или TWOCAPTCHA_KEY в env."
    )


@dp.message(Command("whoami"))
async def cmd_whoami(m: Message):
    if not is_owner(m):
        return
    try:
        cookie = _cookie_or_err()
        uid, name = await asyncio.to_thread(RobloxClient(cookie).whoami)
        await m.answer(f"Куки рабочие: {name} (id={uid})\nИсточник: {current['source']}")
    except Exception as e:
        await m.answer(f"Ошибка: {e}")


@dp.message(Command("login"))
async def cmd_login(m: Message):
    if not is_owner(m):
        return
    arg = (m.text or "").partition(" ")[2].strip()
    if ":" not in arg:
        return await m.answer("Формат: /login username:password")
    username, _, password = arg.partition(":")
    username, password = username.strip(), password.strip()
    if not username or not password:
        return await m.answer("Формат: /login username:password")

    try:
        await m.delete()
    except Exception:
        pass

    await m.answer(f"Логинюсь как {username}…")
    try:
        cookie = await roblox_login(username, password)
    except Exception as e:
        log.exception("login")
        return await m.answer(f"Не получилось: {e}")

    current["cookie"] = cookie
    current["source"] = "login"

    try:
        uid, name = await asyncio.to_thread(RobloxClient(cookie).whoami)
        await m.answer(f"Залогинен: {name} (id={uid})\nКуки сохранена в памяти. /whoami — проверка.")
    except Exception as e:
        await m.answer(f"Логин прошёл, но whoami не отработал: {e}")


@dp.message(Command("logout"))
async def cmd_logout(m: Message):
    if not is_owner(m):
        return
    current["cookie"] = ROBLOSECURITY_ENV
    current["source"] = "env" if ROBLOSECURITY_ENV else "none"
    await m.answer("Сброшено на куки из env." if ROBLOSECURITY_ENV else "Куки очищена (в env пусто).")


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

    try:
        cookie = _cookie_or_err()
    except Exception as e:
        return await m.answer(str(e))

    await m.answer(f"Создаю «{name}»…")
    client = RobloxClient(cookie)
    try:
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


# ─────── webhook (Render) / polling (local) ───────
async def health(request: web.Request) -> web.Response:
    return web.Response(text="ok")


async def on_startup(bot: Bot):
    if WEBHOOK_MODE:
        webhook_path = f"/webhook/{WEBHOOK_SECRET}" if WEBHOOK_SECRET else "/webhook"
        webhook_url = f"{RENDER_EXTERNAL_URL}{webhook_path}"
        await bot.set_webhook(
            webhook_url,
            secret_token=WEBHOOK_SECRET or None,
            allowed_updates=dp.resolve_used_update_types(),
            drop_pending_updates=True,
        )
        log.info("Webhook установлен: %s", webhook_url)


async def on_shutdown(bot: Bot):
    if WEBHOOK_MODE:
        await bot.delete_webhook()
        log.info("Webhook удалён")


async def main():
    bot = Bot(BOT_TOKEN)
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    if WEBHOOK_MODE:
        webhook_path = f"/webhook/{WEBHOOK_SECRET}" if WEBHOOK_SECRET else "/webhook"
        app = web.Application()
        app.router.add_get("/", health)
        app.router.add_get("/healthz", health)

        handler = SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=WEBHOOK_SECRET or None)
        handler.register(app, path=webhook_path)
        setup_application(app, dp, bot=bot)

        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, host="0.0.0.0", port=PORT)
        await site.start()
        log.info("Webhook-сервер на порту %s, путь %s", PORT, webhook_path)

        stop = asyncio.Event()
        try:
            await stop.wait()
        finally:
            await runner.cleanup()
            await bot.session.close()
    else:
        log.info("Polling mode")
        await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
