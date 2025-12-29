# bot/bot.py
# Телеграм‑бот мониторинга: статус экранов, логи, алерты по падению ПО и камерам/HDMI (отдельные блоки).

import os
import asyncio
import aiohttp
import logging
import time
import re
from typing import Dict, List, Iterable
from urllib.parse import quote

from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Message, BufferedInputFile
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
BACKEND_URL = os.getenv("BACKEND_URL")  # например, https://digital-monitoring-service.onrender.com

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

CHAT_IDS: set[int] = set()
CHAT_TYPES: Dict[int, str] = {}  # chat_id -> type (private/group/supergroup/...)
PREV_STATUS: Dict[str, dict] = {}  # screen_id -> последнее состояние

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("bot")

def normalize_screen_id(raw_id: str) -> str:
    """Normalize screen_id in the same way as backend/agent."""
    normalized = re.sub(r"[^\w\s-]", "", raw_id)
    normalized = re.sub(r"[\s_-]+", "_", normalized)
    return normalized.lower().strip("_")


# -------------------- HTTP обёртки --------------------


async def backend_get(path: str):
    url = f"{BACKEND_URL}{path}"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as resp:
            if resp.status != 200:
                raise Exception(await resp.text())
            return await resp.json()


async def backend_delete(path: str):
    url = f"{BACKEND_URL}{path}"
    async with aiohttp.ClientSession() as session:
        async with session.delete(url) as resp:
            if resp.status != 200:
                raise Exception(await resp.text())
            return await resp.json()


# -------------------- Утилиты --------------------


def remember_chat(message: Message):
    """Запоминаем чат, чтобы слать алерты (игнорируем личку по умолчанию)."""
    if message.chat and message.chat.id:
        CHAT_IDS.add(message.chat.id)
        if message.chat.type:
            CHAT_TYPES[message.chat.id] = message.chat.type


def _detect_device_from_alert(line: str) -> Iterable[str]:
    """Определяем устройство по строке лога (подстраховка, если бек не передал camera_issue_devices)."""
    l = line.lower()
    devices = set()
    if "device 0" in l or "usb" in l:
        devices.add("USB")
    return devices


def infer_devices(camera_issue_devices: List[str], camera_alerts: List[str]) -> List[str]:
    """Возвращает список устройств из бекенда, иначе пытается угадать по тексту алертов."""
    if camera_issue_devices:
        return camera_issue_devices
    inferred = set()
    for line in camera_alerts or []:
        inferred.update(_detect_device_from_alert(line))
    return sorted(inferred)


# -------------------- Команды --------------------


@dp.message(Command("start"))
async def start(message: Message):
    remember_chat(message)
    await message.answer(
        "Привет! Команды:\n"
        "/status - список экранов\n"
        "/screen <id> - детали\n"
        "/log <id> - скачать логи\n"
        "/getip <id> - IP для SSH\n"
        "/listips - все IP\n"
        "/listall - все экраны\n"
        "/forget <id> - удалить\n"
        "/cleanup - удалить все оффлайн экраны"
    )


@dp.message(Command("status"))
async def status(message: Message):
    remember_chat(message)
    try:
        screens = await backend_get("/api/status")
    except Exception as ex:
        return await message.answer(f"Ошибка запроса backend: {ex}")

    if not screens:
        return await message.answer("Нет зарегистрированных экранов.")

    lines = []
    for s in screens:
        emoji = "🟢" if s["online"] and s["software_running"] else "🔴"
        cam_flag = " CAM" if s.get("camera_issue") else ""
        hdmi_flag = " HDMI" if s.get("hdmi_issue") else ""
        
        display = s.get("display_name") or s.get("hostname") or s["screen_id"]
        lines.append(f"{emoji} *{display}*{cam_flag}{hdmi_flag}")
        
    await message.answer("\n".join(lines), parse_mode="Markdown")


@dp.message(Command("log"))
async def log_cmd(message: Message):
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        return await message.answer("Укажи экран: /log <screen_id>")

    remember_chat(message)
    screen_id = args[1]

    try:
        s = await backend_get(f"/api/screen/{screen_id}")
    except Exception as ex:
        return await message.answer(f"Не удалось получить логи: {ex}")

    sys_log = s.get("system_log_tail", "")
    people_log = s.get("people_log_tail", "")

    if not sys_log and not people_log:
        return await message.answer("Логи пустые.")

    # Шлём хвосты логов файлами
    if sys_log:
        data = sys_log.encode("utf-8", errors="ignore")
        await message.answer_document(
            BufferedInputFile(data, filename=f"{screen_id}_system_log.txt"),
            caption="System log tail",
        )

    if people_log:
        data = people_log.encode("utf-8", errors="ignore")
        await message.answer_document(
            BufferedInputFile(data, filename=f"{screen_id}_people_log.txt"),
            caption="People log tail",
        )


@dp.message(Command("screen"))
async def screen(message: Message):
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        return await message.answer("Укажи экран: /screen <screen_id>")

    remember_chat(message)
    screen_id = args[1]

    try:
        s = await backend_get(f"/api/screen/{screen_id}")
    except Exception as ex:
        return await message.answer(f"Экран не найден: {ex}")

    emoji = "🟢" if s["online"] and s["software_running"] else "🔴"

    sys_log = s.get("system_log_tail", "")[-1500:]
    people_log = s.get("people_log_tail", "")[-1500:]

    text = (
        f"{emoji} *{s['screen_id']}*\n\n"
        f"online: `{s['online']}`\n"
        f"software_running: `{s['software_running']}`\n"
        f"camera_issue: `{s.get('camera_issue', False)}` ({', '.join(s.get('camera_issue_devices', []))})\n"
        f"hdmi_issue: `{s.get('hdmi_issue', False)}` ({'; '.join(s.get('hdmi_connectors', [])) or 'n/a'})\n"
        f"last heartbeat: `{s['last_heartbeat']}`\n\n"
        f"*System log:*\n```{sys_log}```\n\n"
        f"*People log:*\n```{people_log}```"
    )

    await message.answer(text, parse_mode="Markdown")


@dp.message(Command("getip"))
async def getip_cmd(message: Message):
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        return await message.answer("Укажи экран: /getip <screen_id>")

    remember_chat(message)
    screen_id = args[1]

    try:
        s = await backend_get(f"/api/screen/{screen_id}")
    except Exception as ex:
        return await message.answer(f"Экран не найден: {ex}")

    external_ip = s.get("external_ip")
    hostname = s.get("hostname", "unknown")
    modem_info = s.get("modem_info", {})
    last_heartbeat = s.get("last_heartbeat", "N/A")
    online = s.get("online", False)

    if not external_ip:
        status_emoji = "🔴" if not online else "🟡"
        return await message.answer(
            f"{status_emoji} *Внешний IP не определен*\n\n"
            f"Экран: `{screen_id}`\n"
            f"Hostname: `{hostname}`\n"
            f"Online: `{online}`\n"
            f"Heartbeat: `{last_heartbeat}`\n\n"
            f"_Возможные причины:_\n"
            f"• Агент еще не отправил данные\n"
            f"• USB модем не подключен\n"
            f"• Нет интернет-соединения",
            parse_mode="Markdown",
        )

    ssh_user = "predator"
    ssh_cmd = f"ssh {ssh_user}@{external_ip}"

    text = (
        f"🟢 *Внешний IP для {screen_id}*\n\n"
        f"📍 IP: `{external_ip}`\n"
        f"💻 Hostname: `{hostname}`\n"
        f"🕐 Обновлено: `{last_heartbeat}`\n"
    )

    if modem_info and isinstance(modem_info, dict):
        text += "\n📡 *Модем:*\n"

        if modem_info.get("usb_device"):
            usb = modem_info["usb_device"]
            if len(usb) > 60:
                usb = usb[:60] + "..."
            text += f"• USB: `{usb}`\n"

        if modem_info.get("default_interface"):
            text += f"• Интерфейс: `{modem_info['default_interface']}`\n"

        if modem_info.get("local_ip"):
            text += f"• Локальный IP: `{modem_info['local_ip']}`\n"

        if modem_info.get("network_interfaces"):
            ifaces = ", ".join(modem_info["network_interfaces"])
            text += f"• Интерфейсы: `{ifaces}`\n"

        if "internet_connected" in modem_info:
            conn = "✓ Подключен" if modem_info["internet_connected"] else "✗ Отключен"
            text += f"• Интернет: `{conn}`\n"

        if modem_info.get("os"):
            text += f"• ОС: `{modem_info['os']} {modem_info.get('os_release', '')}`\n"

    text += f"\n🔑 *SSH:*\n```\n{ssh_cmd}\n```"

    await message.answer(text, parse_mode="Markdown")


@dp.message(Command("listips"))
async def listips_cmd(message: Message):
    """Показать IP всех экранов."""
    remember_chat(message)

    try:
        screens = await backend_get("/api/status")
    except Exception as ex:
        return await message.answer(f"Ошибка: {ex}")

    if not screens:
        return await message.answer("Нет экранов.")

    lines = ["🌐 *IP адреса:*\n"]

    for s in screens:
        screen_id = s["screen_id"]
        external_ip = s.get("external_ip", "N/A")
        online = "🟢" if s.get("online") else "🔴"

        if external_ip and external_ip != "N/A":
            lines.append(f"{online} *{screen_id}*: `{external_ip}`")
        else:
            lines.append(f"{online} *{screen_id}*: _не определен_")

    await message.answer("\n".join(lines), parse_mode="Markdown")


@dp.message(Command("listall"))
async def listall_cmd(message: Message):
    """Показать все экраны с точными именами для удаления."""
    remember_chat(message)

    try:
        screens = await backend_get("/api/status")
    except Exception as ex:
        return await message.answer(f"❌ Ошибка: {ex}")

    if not screens:
        return await message.answer("ℹ️ База данных пуста.")

    lines = ["📋 **Все экраны в базе:**\n"]
    for idx, s in enumerate(screens, 1):
        screen_id = s["screen_id"]
        hostname = s.get("hostname", "N/A")
        online = "🟢" if s.get("online") else "🔴"
        software = "✅" if s.get("software_running") else "❌"

        lines.append(
            f"{idx}. {online} {software} **ID:** `{screen_id}`\n"
            f"   Hostname: `{hostname}`\n"
            f"   Команда: `/forget {screen_id}`\n"
        )

    await message.answer("\n".join(lines), parse_mode="Markdown")


@dp.message(Command("forget"))
async def forget_cmd(message: Message):
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        return await message.answer("Укажи экран: /forget <screen_id>")

    remember_chat(message)
    screen_id_raw = parts[1].strip()
    screen_id = normalize_screen_id(screen_id_raw)
    
    # Логируем что пытаемся удалить
    logger.info(
        "Attempting to delete screen: '%s' -> normalized: '%s'",
        screen_id_raw,
        screen_id,
    )

    # URL-encode специальных символов для HTTP запроса
    encoded_screen_id = quote(screen_id, safe='')
    logger.info("Encoded screen_id: '%s'", encoded_screen_id)
    
    try:
        result = await backend_delete(f"/api/screen/{encoded_screen_id}")
        
        # Успешно удалено из БД
        # Удаляем из локального кеша
        if screen_id in PREV_STATUS:
            del PREV_STATUS[screen_id]
            logger.info("Removed %s from PREV_STATUS cache", screen_id)
        
        await message.answer(
            f"✅ Экран `{screen_id}` удален из базы данных.",
            parse_mode="Markdown"
        )
            
    except Exception as ex:
        logger.exception("Delete failed for '%s'", screen_id)
        error_msg = str(ex)
        
        # Если экран не найден в БД - всё равно пытаемся удалить из кеша
        if "Not Found" in error_msg or "404" in error_msg:
            was_in_cache = screen_id in PREV_STATUS
            
            if was_in_cache:
                del PREV_STATUS[screen_id]
                logger.info("Removed %s from cache (not in DB)", screen_id)
            
            # Показываем список доступных экранов
            try:
                screens = await backend_get("/api/status")
                if screens:
                    available = "\n".join([f"• `{s['screen_id']}`" for s in screens])
                    cache_msg = " Удален из кеша бота." if was_in_cache else ""
                    await message.answer(
                        f"ℹ️ Экран `{screen_id}` не найден в базе данных.{cache_msg}\n\n"
                        f"📋 Доступные экраны:\n{available}",
                        parse_mode="Markdown"
                    )
                else:
                    cache_msg = " Удален из кеша бота." if was_in_cache else ""
                    await message.answer(
                        f"ℹ️ Экран `{screen_id}` не найден в базе данных.{cache_msg}\n"
                        f"База данных пуста.",
                        parse_mode="Markdown"
                    )
            except:
                cache_msg = " Удален из кеша бота." if was_in_cache else ""
                await message.answer(
                    f"ℹ️ Экран `{screen_id}` не найден в базе данных.{cache_msg}",
                    parse_mode="Markdown"
                )
        else:
            # Другая ошибка
            await message.answer(f"❌ Ошибка удаления: {ex}")

# -------------------- Алерты --------------------


@dp.message(Command("cleanup"))
async def cleanup_cmd(message: Message):
    """Удалить все оффлайн экраны из базы данных."""
    remember_chat(message)

    try:
        screens = await backend_get("/api/status")

        if not screens:
            return await message.answer("ℹ️ База данных пуста.")

        offline = [s for s in screens if not s.get("online")]

        if not offline:
            return await message.answer("✅ Все экраны онлайн. Нечего удалять.")

        offline_list = "\n".join(
            [f"• `{s['screen_id']}` ({s.get('hostname', 'N/A')})" for s in offline]
        )

        await message.answer(
            f"🗑 **Найдено оффлайн экранов: {len(offline)}**\n\n"
            f"{offline_list}\n\n"
            "Удаляю...",
            parse_mode="Markdown",
        )

        deleted = []
        failed = []

        for s in offline:
            screen_id = s["screen_id"]
            try:
                encoded_id = quote(screen_id, safe="")
                await backend_delete(f"/api/screen/{encoded_id}")
                deleted.append(screen_id)

                if screen_id in PREV_STATUS:
                    del PREV_STATUS[screen_id]
            except Exception as e:
                logger.error("Failed to delete %s: %s", screen_id, e)
                failed.append(screen_id)

        result_msg = f"✅ **Удалено: {len(deleted)}**\n"

        if deleted:
            result_msg += "\n".join([f"• `{sid}`" for sid in deleted])

        if failed:
            result_msg += f"\n\n❌ **Ошибки: {len(failed)}**\n"
            result_msg += "\n".join([f"• `{sid}`" for sid in failed])

        await message.answer(result_msg, parse_mode="Markdown")
    except Exception as ex:
        await message.answer(f"❌ Ошибка: {ex}")


async def poll_alerts(interval: int = 20):
    """Периодически опрашиваем /api/status и шлём алерты в группы."""
    global PREV_STATUS
    while True:
        await asyncio.sleep(interval)
        try:
            screens: List[dict] = await backend_get("/api/status")
        except Exception:
            logger.exception("Failed to fetch /api/status")
            continue

        # отправляем алерты только в чаты-группы/каналы, не в личку; если нет групп, шлем всем
        target_chats = [cid for cid in CHAT_IDS if CHAT_TYPES.get(cid) != "private"] or list(CHAT_IDS)
        logger.info("poll_alerts: %s screens, targets=%s", len(screens), target_chats)

        for s in screens:
            screen_id = s["screen_id"]
            display_name = s.get("display_name") or s.get("hostname") or screen_id
            ok_now = s["online"] and s["software_running"]
            cam_issue_now = s.get("camera_issue", False)
            cam_devices_now = infer_devices(s.get("camera_issue_devices", []), s.get("camera_alerts", []))
            hdmi_issue_now = s.get("hdmi_issue", False)
            hdmi_connectors_now = s.get("hdmi_connectors", [])
            prev = PREV_STATUS.get(screen_id)
            prev_ok = prev["online"] and prev["software_running"] if prev else None
            prev_cam_issue = prev.get("camera_issue") if prev else None
            prev_cam_devices = prev.get("camera_issue_devices") if prev else None
            prev_cam_alert_sent = prev.get("camera_alert_sent") if prev else False
            prev_cam_alert_ts = prev.get("camera_alert_ts") if prev else 0.0
            prev_hdmi_issue = prev.get("hdmi_issue") if prev else None
            prev_hdmi_alert_sent = prev.get("hdmi_alert_sent") if prev else False
            prev_hdmi_alert_ts = prev.get("hdmi_alert_ts") if prev else 0.0

            if prev_ok is True and not ok_now:
                reasons = []
                if not s["online"]:
                    reasons.append("экран офлайн")
                if not s["software_running"]:
                    reasons.append("ПО не работает")
                reason_text = "; ".join(reasons) if reasons else "причина неизвестна"
                msg = f"⚠️ Экран {screen_id} упал: {reason_text}. Посмотрите логи: /log {screen_id}"
                msg = msg.replace(screen_id, display_name, 1)
                logger.warning("Alert down: %s (%s)", screen_id, reason_text)
                for chat_id in target_chats:
                    try:
                        await bot.send_message(chat_id, msg)
                    except Exception:
                        pass

            if prev_ok is False and ok_now:
                msg = f"🟢 Экран {screen_id} восстановился: онлайн, ПО запущено."
                msg = msg.replace(screen_id, display_name, 1)
                logger.info("Alert up: %s", screen_id)
                for chat_id in target_chats:
                    try:
                        await bot.send_message(chat_id, msg)
                    except Exception:
                        pass

            # --- Камеры (USB) ---
            camera_alert_sent = prev_cam_alert_sent
            camera_alert_ts = prev_cam_alert_ts

            if cam_issue_now:
                should_alert_camera = (
                    prev_cam_issue is False
                    or prev_cam_issue is None
                    or not prev_cam_alert_sent
                    or (time.time() - prev_cam_alert_ts) > 300  # дублируем раз в 5 минут при длительной проблеме
                )
                if should_alert_camera:
                    device_text = ", ".join(cam_devices_now) if cam_devices_now else "USB камера"
                    msg = f"⚠️ Проблема с {device_text} на {screen_id}. Посмотрите логи: /log {screen_id}"
                    msg = msg.replace(screen_id, display_name, 1)
                    logger.warning("Camera alert %s devices=%s targets=%s", screen_id, cam_devices_now, target_chats)
                    if target_chats:
                        for chat_id in target_chats:
                            try:
                                await bot.send_message(chat_id, msg)
                                camera_alert_sent = True
                                camera_alert_ts = time.time()
                            except Exception:
                                pass
                    else:
                        logger.warning("Camera alert %s skipped: no target chats registered", screen_id)
            else:
                if prev_cam_issue:
                    device_text = ", ".join(prev_cam_devices or cam_devices_now or []) or "USB камера"
                    msg = f"🟢 {device_text} восстановились на {screen_id}."
                    msg = msg.replace(screen_id, display_name, 1)
                    logger.info("Camera recovered %s devices=%s targets=%s", screen_id, prev_cam_devices or cam_devices_now, target_chats)
                    if target_chats:
                        for chat_id in target_chats:
                            try:
                                await bot.send_message(chat_id, msg)
                            except Exception:
                                pass
                camera_alert_sent = False
                camera_alert_ts = 0.0

            s["camera_issue_devices"] = cam_devices_now
            s["camera_alert_sent"] = camera_alert_sent
            s["camera_alert_ts"] = camera_alert_ts

            # HDMI alerts
            hdmi_alert_sent = prev_hdmi_alert_sent
            hdmi_alert_ts = prev_hdmi_alert_ts
            if hdmi_issue_now:
                should_alert_hdmi = (
                    prev_hdmi_issue is False
                    or prev_hdmi_issue is None
                    or not prev_hdmi_alert_sent
                    or (time.time() - prev_hdmi_alert_ts) > 300
                )
                if should_alert_hdmi:
                    details = "; ".join(hdmi_connectors_now) if hdmi_connectors_now else "нет статуса"
                    msg = f"⚠️ HDMI проблема на {screen_id}: {details}"
                    msg = msg.replace(screen_id, display_name, 1)
                    logger.warning("HDMI alert %s connectors=%s targets=%s", screen_id, hdmi_connectors_now, target_chats)
                    if target_chats:
                        for chat_id in target_chats:
                            try:
                                await bot.send_message(chat_id, msg)
                                hdmi_alert_sent = True
                                hdmi_alert_ts = time.time()
                            except Exception:
                                pass
            else:
                if prev_hdmi_issue:
                    details = "; ".join(hdmi_connectors_now) if hdmi_connectors_now else "статус не получен"
                    msg = f"✅ HDMI восстановлен на {screen_id}: {details}"
                    msg = msg.replace(screen_id, display_name, 1)
                    logger.info("HDMI recovered %s connectors=%s targets=%s", screen_id, hdmi_connectors_now, target_chats)
                    if target_chats:
                        for chat_id in target_chats:
                            try:
                                await bot.send_message(chat_id, msg)
                            except Exception:
                                pass
                hdmi_alert_sent = False
                hdmi_alert_ts = 0.0

            s["hdmi_alert_sent"] = hdmi_alert_sent
            s["hdmi_alert_ts"] = hdmi_alert_ts
            PREV_STATUS[screen_id] = s


# -------------------- Точка входа --------------------


async def main():
    asyncio.create_task(poll_alerts())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
