"""Telegram'dagi katta faylning bir bo'lagini MTProto orqali yuklab, stdout'ga yozadi.

Bosh jarayon (kino_import) buni har ~100 MB uchun alohida ishga tushiradi: Telethon uzoq
yuklashda xotirani qaytarmaydi va 512 MB lik Render serverida ~550 MB dan keyin jarayon
o'ldirilardi. Qisqa umrli jarayon tugagach, uning xotirasi to'liq bo'shaydi.

Django'siz ishlaydi. Maxfiy qiymatlar argument emas, muhit o'zgaruvchilari bilan keladi
(ps ro'yxatida ko'rinmasligi uchun):
  TG_API_ID, TG_API_HASH, TG_SESSION — avtorizatsiya qilingan bot sessiyasi;
  TG_MESSAGE_ID — botning shaxsiy chatidagi xabar;
  TG_OFFSET, TG_LIMIT — bayt: qayerdan va qancha (TG_OFFSET 512 KB ga karrali).
Chiqish kodi: 0 — tayyor, 3 — xabar topilmadi, boshqasi — xato (sababi stderr'da).
"""
import asyncio
import os
import sys

REQUEST_SIZE = 512 * 1024


async def main():
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    offset = int(os.environ["TG_OFFSET"])
    limit = int(os.environ["TG_LIMIT"])
    client = TelegramClient(
        StringSession(os.environ["TG_SESSION"]),
        int(os.environ["TG_API_ID"]),
        os.environ["TG_API_HASH"],
        connection_retries=5,
        request_retries=5,
    )
    await client.connect()
    try:
        if not await client.is_user_authorized():
            print("MTProto sessiyasi avtorizatsiyadan o'tmagan.", file=sys.stderr)
            return 2
        message = await client.get_messages(None, ids=int(os.environ["TG_MESSAGE_ID"]))
        if message is None or not message.media:
            return 3
        out = sys.stdout.buffer
        chunks = -(-limit // REQUEST_SIZE)  # yuqoriga yaxlitlash
        async for chunk in client.iter_download(
            message.media, offset=offset, limit=chunks, request_size=REQUEST_SIZE
        ):
            out.write(chunk)
        out.flush()
        return 0
    finally:
        await client.disconnect()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
