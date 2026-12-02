# Userbot Agent 2 (24/7 Cloud Media Forwarder)

Telegram shaxsiy chatlariga kelgan rasm, video, dumaloq video xabar (krujok) va bir martalik (View Once) fayllarni belgilangan Telegram kanaliga avtomatik uzatuvchi FastAPI + Telethon agenti.

## Muhit o'zgaruvchilari (Render Environment Variables)

Barcha maxfiy ma'lumotlar faqat `.env` (lokal) yoki Render Environment Variables orqali beriladi:

- `TELEGRAM_API_ID` — Telegram API ID
- `TELEGRAM_API_HASH` — Telegram API Hash
- `TELEGRAM_STRING_SESSION` — Telethon `StringSession`
- `ALBUM_TARGET` — Kanal ID (`-100...`), `@username` yoki yopiq taklif havolasi (`https://t.me/+...`)
- `ALLOWED_CONTACTS_JSON` — Ixtiyoriy boshlang'ich kontaktlar JSON
- `RENDER_EXTERNAL_URL` — Ichki keep-alive ping uchun servis URL manzili

## Telegram buyruqlari

- `agent ruxsat` — Kontakt, bot, guruh yoki kanaldan uzatishga ruxsat berish (Saved Messages'da `agent ruxsat @kanal` ham ishlaydi)
- `agent stop` — Manbadan uzatishni to'xtatish
- `agent tarix 1000` / `agent tarix cheksiz` — Avvalgi oxirgi N ta yoki barcha videolarni eskidan-yangiga ko'chirish (`agent tarix stop` to'xtatadi)
- `agent uzat` — Reply qilingan media faylni darhol kanalga yuborish
- `agent statistika` — Bugungi va umumiy statistika (`agent statistika reset` tozalaydi)
- `agent navbat` — Hozir yuklanayotgan videolar va oxirgi uzatish tezligi
- `agent jadval` — Ruxsat berilganlar ro'yxatini ko'rish
- `agent holat` — Shu chatdagi holatni tekshirish
- `agent kanal <ID|havola>` — Maqsadli kanalni o'zgartirish
- `agent on` / `agent off` — Uzatishni yoqish yoki o'chirish
- `agent menyu` — Barcha buyruqlar ro'yxati

## Lokal ishga tushirish va Session yaratish

```bash
python3 generate_session.py
python3 deploy_render.py
```
