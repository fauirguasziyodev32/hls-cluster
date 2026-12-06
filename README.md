# HLS cluster

Bitta videoni HLS segmentlarga bo'lib, bir nechta PythonAnywhere akkauntiga taqsimlaydi.

- `manager/` (shu repo) — o'z kompyuteringizda ishlaydigan Django. Videoni `ffmpeg` bilan bo'ladi, akkauntlarga yuklaydi, playlist yaratadi.
- Node — har bir akkauntda ishlaydigan Flask ilova, alohida repoda: <https://github.com/Ziyodullodev/hls-cluster-node>. Segmentlarni va playlistni beradi.

## Manager'ni ishga tushirish

`ffmpeg` o'rnatilgan bo'lishi kerak.

```bash
git clone https://github.com/Ziyodullodev/hls-cluster.git
cd hls-cluster/manager
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

Keyin <http://127.0.0.1:8000/admin/> ga kiring.

## Ishlatish

1. **Accounts** bo'limida har bir akkauntni qo'shing: `username`, `api_token` (PythonAnywhere'da Account → API token), `quota_mb`.
2. Akkauntlarni belgilab, **"Flask node'ni o'rnatish"** amalini bajaring. U web app yaratadi va WSGI faylni yozadi; node birinchi ishga tushganda kodni `hls-cluster-node` reposidan o'zi `git clone` qiladi.
3. **"Node ishlayaptimi tekshirish"** amali `/health` javobini va kod versiyasini ko'rsatadi.
4. **Videos** bo'limida video qo'shing: faylni yuklang yoki `source_path` ga kompyuterdagi to'liq yo'lini yozing.
5. Videoni belgilab, **"Bo'lish va akkauntlarga yuklash"** amalini bajaring. Jarayon fonda ketadi; sahifani yangilab `progress` ustunini kuzating.
6. Holat `Tayyor` bo'lgach, **ochish** havolasi playerni ochadi.

Video uchun avval HLS segmentlari hajmi hisoblanadi. Yoqilgan akkauntlarning bo'sh quota'si ishlatiladi; yetmagan 200 MB profillar UUID username bilan birma-bir yaratiladi. Barcha kerakli akkauntlar tayyor bo'lgandan keyingina segmentlar yuklanadi. Jarayon bosqichi video yozuvidagi izohda ko'rinadi.

## Video API

Video API `X-API-Key` header bilan himoyalangan. Render'da `VIDEO_API_KEY` avtomatik yaratiladi; API klientiga shu qiymatni xavfsiz ulashing. Lokal ishga tushirish uchun `manager/.env` ga o'zingiz yaratgan kuchli `VIDEO_API_KEY` ni kiriting. `VIDEO_API_MAX_UPLOAD_MB` multipart upload chegarasini belgilaydi (standart 500 MB). Barcha javoblar JSON, thumbnail endpointi esa rasm yoki R2 presigned URL'iga redirect qaytaradi.

| Amal | Method va endpoint |
|---|---|
| Video ro'yxati (`?page=1&page_size=20&status=ready`) | `GET /api/v1/videos/` |
| Video va status tafsilotlari | `GET /api/v1/videos/<uid>/` |
| Multipart video yuklash (`file`, ixtiyoriy `title`, `transcode`) va processing boshlash | `POST /api/v1/videos/` |
| R2'ga to'g'ridan-to'g'ri yuklash uchun presigned URL olish | `POST /api/v1/videos/presign/` |
| Presigned upload tugagach processing boshlash yoki xatoli videoni qayta urinish | `POST /api/v1/videos/<uid>/process/` |
| Thumbnail olish | `GET /api/v1/videos/<uid>/thumbnail/` |
| Videoni va nodelardagi segmentlarini o'chirish | `DELETE /api/v1/videos/<uid>/` |

Presigned upload javobidagi URL'ga `PUT` qilib faylni yuboring, so'ng `process_url` ga `POST` qiling. R2 o'chirilgan bo'lsa, presigned upload ishlamaydi; multipart upload lokal storage'ga tushadi. Katta fayllarda R2 usulidan foydalaning.

## Mobil ilova uchun backend API v2

Mobil client API base URL: `https://videos.ziyodev.uz`. Ilova ichiga v1 dagi umumiy `X-API-Key`ni joylamang. Birinchi ishga tushganda `POST /api/v2/session/` so'rovi yangi anonim profil ochadi; javobdagi `user_id` va `access_token`ni xavfsiz saqlang. Keyingi v2 so'rovlarida `Authorization: Bearer <access_token>` headerini yuboring. `user_id` identifikator, token esa profil egasini tasdiqlaydigan maxfiy credential.

API contract, JSON namunalari, upload bosqichlari, xatolar va mobil AI uchun integratsiya ko'rsatmasi: [docs/mobile-api.md](docs/mobile-api.md).

Production'da email OTP ishlashi uchun `EMAIL_HOST`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD` va `DEFAULT_FROM_EMAIL` sozlang. R2 va processing serverida ffmpeg/ffprobe ishlashi kerak. Yangi domen Render sozlamalarida `DJANGO_ALLOWED_HOSTS` va `MANAGER_PUBLIC_URL` sifatida kiritilgan.

## Telegram bot

BotFather'dan olingan tokenni `manager/.env` fayliga, admin Telegram user ID'sini va tasodifiy webhook secret'ni kiriting:

```dotenv
TELEGRAM_BOT_TOKEN=123456:bot-token
TELEGRAM_ADMIN_ID=123456789
TELEGRAM_WEBHOOK_SECRET=long-random-secret
MANAGER_PUBLIC_URL=https://manager.example.com
```

Webhook serveri internetdan HTTPS orqali ochiq bo'lishi kerak. So'ng webhook'ni o'rnating va Django serverini ishga tushiring:

```bash
python manage.py set_telegram_webhook
python manage.py runserver
```

Botda `/start` salomlashadi, botga yuborilgan video esa mavjud HLS qayta ishlash oqimiga qo'shiladi. `/videos` oxirgi videolarni va tayyor videolar uchun watch havolalarini ko'rsatadi. Video hajmi Telegram Bot API yuklab olish chegarasiga ko'ra 20 MB bilan cheklangan. Bot boshqa Telegram user ID'lariga va guruh xabarlariga javob bermaydi.

Terminal orqali ham bo'ladi:

```bash
python manage.py process_video --path /to/video.mp4 --title "Mening videom"
```

## Node kodini yangilash

`hls-cluster-node` reposida `flask_app.py` ni o'zgartirib, GitHub'ga push qiling. Keyin admin panelda barcha akkauntlarni belgilab, **"Kodni yangilash (git pull + reload)"** amalini bajaring: har bir node `git pull` qiladi va qayta yuklanadi.

Qo'lda yangilash (PythonAnywhere Bash konsolida), keyin Web sahifasida Reload:

```bash
git -C ~/hls-cluster-node pull
```

Avtomatik o'rnatish ishlamasa, nodeni qo'lda o'rnatish:

```bash
git clone https://github.com/Ziyodullodev/hls-cluster-node.git ~/hls-cluster-node
```

So'ng Web sahifasida Flask web app oching va WSGI faylga yozing:

```python
import sys
sys.path.insert(0, "/home/<username>/hls-cluster-node")
from flask_app import app as application
```

Bu holda masofadan yangilash ishlashi uchun managerdagi "Flask node'ni o'rnatish" amalini bir marta bajarish kerak (u WSGI faylga maxfiy kalitni yozadi).

## Render + Neon'ga deploy

Manager Render'da, baza Neon'da ishlaydi. Video yuklashni Render'dagi admin orqali ham, o'z kompyuteringizdan ham qilish mumkin; ikkalasi bitta Neon bazasiga ulanadi.

1. **Neon:** <https://neon.tech> da loyiha oching va ulanish satrini (`postgresql://...?sslmode=require`) nusxalang.
2. **Lokal:** `manager/.env` ga `DATABASE_URL=<ulanish satri>` yozing, so'ng jadvallar va admin foydalanuvchini yarating:

   ```bash
   python manage.py migrate
   python manage.py createsuperuser
   ```

3. **Render:** New → Blueprint, shu reponi tanlang. `render.yaml` servisni o'zi sozlaydi; faqat `DATABASE_URL` ga Neon ulanish satrini kiritasiz.
4. **Video qo'shish:** Render'dagi admin orqali (kichik videolar) yoki lokalda `python manage.py process_video --path /to/video.mp4 --title "..."` (katta videolar). Ikkala holatda ham video Render'dagi `/watch/<uid>/` da ko'rinadi.

Eslatmalar:

- Lokal SQLite'dagi ma'lumotlar Neon'ga o'zi ko'chmaydi. Ko'chirish uchun `DATABASE_URL` siz `python manage.py dumpdata videos > data.json`, keyin `DATABASE_URL` bilan `python manage.py loaddata data.json`. `data.json` ichida tokenlar bor, uni commit qilmang.
- Render bepul tarifining cheklovlari video yuklashga ta'sir qiladi:
  - Servis 15 daqiqa so'rov kelmasa uxlaydi va jarayon uziladi. Yuklash tugaguncha admin sahifasini vaqti-vaqti bilan yangilab turing.
  - Disk vaqtinchalik: restart yoki deploy'da yuklangan fayl o'chadi. Video "Jarayonda" holatida qotib qolsa, faylni qaytadan yuklab, amalni yana bosing.
  - CPU juda kichik: qayta kodlash kerak bo'lgan (HEVC, ProRes va h.k.) videolar juda sekin ishlaydi. H.264/AAC videolar tez o'tadi.
  - Katta videolarni (taxminan 300 MB dan yuqori) lokalda yuklash ishonchliroq.
- Start buyrug'ida bitta worker ishlatiladi (`--workers 1 --threads 4 --worker-class gthread`): fon jarayoni shu jarayon ichida ketadi va uzoq davom etadigan fayl yuklash vaqt chegarasiga urilmaydi.
- `PROCESSING_ENABLED=0` qilsangiz, bu serverda video bo'lish/yuklash o'chadi va faqat ko'rish qoladi.
- `DJANGO_DEBUG=0` bo'lganda `DJANGO_SECRET_KEY` majburiy; `render.yaml` uni o'zi yaratadi.

## O'z domeningiz (`videos.ziyodev.uz`)

Render bergan `*.onrender.com` o'rniga o'z domeningizda ochish uchun kod o'zgartirish shart emas — hammasi env orqali:

1. **Render → servis → Settings → Custom Domains → Add Custom Domain**: `videos.ziyodev.uz` ni qo'shing. Render sizga qiymat beradi (odatda `CNAME` → `<servis>.onrender.com`).
2. **DNS (ziyodev.uz boshqariladigan joyda, masalan Cloudflare):** `videos` uchun `CNAME` yozuvi qo'shing, qiymati Render ko'rsatgan manzil. Cloudflare'da bu yozuvni **DNS only (kulrang bulut)** qilib qo'ying, Render'ning TLS sertifikati o'zi chiqishi uchun. Bir necha daqiqadan keyin Render "Verified / Certificate issued" ko'rsatadi.
3. `render.yaml` ichida `DJANGO_ALLOWED_HOSTS=videos.ziyodev.uz` va `MANAGER_PUBLIC_URL=https://videos.ziyodev.uz` oldindan sozlangan. Agar servisni Blueprint orqali boshqarmasangiz, **Render → Environment** ga qo'lda qo'shing:

   ```
   DJANGO_ALLOWED_HOSTS=videos.ziyodev.uz
   MANAGER_PUBLIC_URL=https://videos.ziyodev.uz
   ```

   `RENDER_EXTERNAL_HOSTNAME` ni Render o'zi beradi, shuning uchun eski `*.onrender.com` manzil ham ishlayveradi. `CSRF_TRUSTED_ORIGINS` (admin'ga kirish/forma uchun) `DJANGO_ALLOWED_HOSTS` dan o'zi yasaladi — qo'shimcha sozlash shart emas.
4. **R2 CORS:** quyidagi `AllowedOrigins` ro'yxatiga `https://videos.ziyodev.uz` ni qo'shing, aks holda yangi domendan R2'ga brauzer orqali yuklash CORS xatosi beradi.
5. Saqlagach Render qayta deploy bo'ladi. `https://videos.ziyodev.uz/healthz` → `ok`, `https://videos.ziyodev.uz/admin/` ochilishi kerak.

## Cloudflare R2: asl videoni xavfsiz saqlash (ixtiyoriy)

R2 ulansa, admin'dagi video sahifasida "R2'ga to'g'ridan-to'g'ri yuklash" oynasi paydo bo'ladi. Fayl brauzerdan to'g'ridan-to'g'ri R2'ga ketadi (server orqali o'tmaydi), qayta ishlash tugaguncha o'sha yerda turadi va server restart bo'lsa ham yo'qolmaydi. `ffmpeg` uni R2'dan oqim qilib o'qiydi; muvaffaqiyatli tugagach fayl R2'dan o'chiriladi.

1. Cloudflare panelida **R2 → Create bucket** (masalan, `hls-sources`). Bucket private qolsin.
2. **R2 → Manage API Tokens → Create API Token**: ruxsat "Object Read & Write", faqat shu bucket uchun. Chiqqan Access Key ID, Secret Access Key va S3 endpoint manzilini saqlab qo'ying.
3. Bucket → **Settings → CORS Policy** ga quyidagini qo'ying (`AllowedOrigins` ga manager manzil(lar)ini yozing):

   ```json
   [
     {
       "AllowedOrigins": ["https://videos.ziyodev.uz", "https://<sizning-servis>.onrender.com", "http://127.0.0.1:8000"],
       "AllowedMethods": ["PUT"],
       "AllowedHeaders": ["*"],
       "MaxAgeSeconds": 3600
     }
   ]
   ```

4. Render'ning Environment bo'limiga (va lokal `.env` ga) to'rtta o'zgaruvchini kiriting:

   ```
   R2_ENDPOINT_URL=https://<account-id>.r2.cloudflarestorage.com
   R2_BUCKET=hls-sources
   R2_ACCESS_KEY_ID=...
   R2_SECRET_ACCESS_KEY=...
   ```

5. Yangi `source_key` maydoni uchun migratsiya deploy paytida o'zi qo'llanadi (lokalda: `python manage.py migrate`).

Eslatmalar:

- To'rttasidan biri bo'sh bo'lsa, R2 o'chiq hisoblanadi va hammasi avvalgidek ishlaydi.
- Yuklashda "tarmoq xatosi yoki bucket'da CORS sozlanmagan" chiqsa, 3-qadamdagi `AllowedOrigins` manzilini tekshiring (oxirida `/` bo'lmasin).
- Jarayon uzilib qolsa, faylni qayta yuklash shart emas: videoni belgilab "Bo'lish va akkauntlarga yuklash" amalini qayta bosing.
- R2 qayta kodlashni tezlashtirmaydi: HEVC/ProRes videolar Render bepul tarifida baribir sekin.

## STT dataset (o'zbek STT uchun audio yuborish)

`/admin/stt-dataset/` (admin menyusida **STT dataset**) — faqat staff uchun sahifa. Tanlangan video va
treklar audiosi STT dataset API'siga (`STT_DATASET_URL`, standart `https://stt.ziyodev.uz/dataset`)
yuboriladi. U yerda har bo'lak STT bilan eshitilib, Telegram kanalida odam tekshiruviga qo'yiladi;
faqat tasdiqlanganlari modelni o'qitishga ketadi.

- **Yuborish tabi.** Video va treklar, filtrlar, bittalab yoki tanlab yuborish. Yuborishdan oldin
  tasdiqlash oynasi chiqadi. Faqat egasi rozi bo'lgan kontentni yuboring.
- **Natijalar tabi.** Holat, tasdiqlangan/rad/kutilayotgan bo'laklar, o'rtacha match. Qatorni
  ochsangiz, har bo'lakni tinglash va uch matnni (yuborilgan / STT eshitgani / tasdiqlangan) diff
  bilan solishtirish mumkin.
- Audio ffmpeg bilan 16 kHz mono Opus 32 kbps'ga chiqariladi. 25 MB dan kattasi ≤ 20 daqiqalik
  qismlarga bo'linadi (`video:<uid>:p2`, ...). Pleer uchun nusxa R2'da `stt-audio/` ostida turadi.
- Trekda vaqt belgili matn (LRC/SRT) bo'lsa, har satr bitta segment bo'lib ketadi (0.5–30 s).
  Videolarda subtitr maydoni yo'q: ular matnsiz yuboriladi va API o'zi bo'ladi.
- Ish fon oqimida bajariladi; natijalar faol yozuv bo'lsa har 3 daqiqada `updated_after` bilan
  olinadi. Video yoki trek o'chirilsa, uning yozuvi API'dan ham o'chiriladi.
- `STT_DATASET_API_KEY` ni Render panelida kiriting (kodga yozmang). Bo'sh bo'lsa, sahifada
  ogohlantirish chiqadi va yuborish o'chiq turadi. API'ga email yoki telefon yuborilmaydi:
  `speaker` — egasining ichki ID si, trekda ijrochi nomi.

## Qanday ishlaydi

- Segmentlar ketma-ket joylanadi: birinchi akkaunt `quota_mb` ga to'lsa, keyingisiga o'tadi.
- Playlist (`index.m3u8`) ichida har bir segment o'z nodening to'liq URL manzili bilan yoziladi. Player kerakli soniyadagi segmentni kerakli serverdan o'zi oladi.
- Playlist har bir nodega ham qo'yiladi, shuning uchun manager o'chiq bo'lsa ham `https://<username>.pythonanywhere.com/watch/<uid>` ishlaydi.
- Yuklash o'rtasida xato bo'lsa, amalni qayta bajaring: qolgan segmentlardan davom etadi.
- **"Nodelardan o'chirish"** amali yoki videoni o'chirish fayllarni akkauntlardan ham o'chiradi.

## Sozlamalar (`manager/config/settings.py`)

- `HLS_SEGMENT_SECONDS` — segment uzunligi (standart 10 soniya).
- `NODE_REPO_URL` — nodelar kod oladigan repo (standart: `hls-cluster-node`; o'z forkingiz bo'lsa, shuni yozing).
- `NODE_PYTHON_VERSION` — PythonAnywhere web app Python versiyasi (standart `python310`).

## Eslatmalar

- Kodek avtomatik tekshiriladi (`ffprobe`): H.264 video va AAC/MP3 audio o'zgarishsiz nusxalanadi, boshqasi (HEVC, ProRes, PCM audio, 10-bit, burilgan telefon videosi) H.264/AAC ga qayta kodlanadi. Sababi video ro'yxatidagi "Izoh / xato" ustunida ko'rinadi.
- `transcode` belgilansa, video har doim qayta kodlanadi.
- API tokenlar bazada ochiq matnda saqlanadi; `db.sqlite3` ni hech kimga bermang.
- PythonAnywhere API'da daqiqalik so'rov limiti bor. Manager 429 javobida kutib, qayta urinadi, shuning uchun katta video sekin yuklanadi.
- Free akkauntdagi 1 ta worker bir vaqtda bitta so'rovga xizmat qiladi.
