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

Render'da manager'ning faqat ko'rish qismi ishlaydi (admin, playlist, `/watch`). Videoni bo'lish va yuklash o'z kompyuteringizda bajariladi; ikkalasi bitta Neon bazasiga ulanadi. Sababi: Render bepul tarifida disk vaqtinchalik, servis 15 daqiqada uxlaydi va resurs kam.

1. **Neon:** <https://neon.tech> da loyiha oching va ulanish satrini (`postgresql://...?sslmode=require`) nusxalang.
2. **Lokal:** `manager/.env` ga `DATABASE_URL=<ulanish satri>` yozing, so'ng jadvallar va admin foydalanuvchini yarating:

   ```bash
   python manage.py migrate
   python manage.py createsuperuser
   ```

3. **Render:** New → Blueprint, shu reponi tanlang. `render.yaml` servisni o'zi sozlaydi; faqat `DATABASE_URL` ga Neon ulanish satrini kiritasiz.
4. **Video qo'shish:** lokalda `python manage.py process_video --path /to/video.mp4 --title "..."`. Tugagach, video Render'dagi `/watch/<uid>/` da ham ko'rinadi.

Eslatmalar:

- Lokal SQLite'dagi ma'lumotlar Neon'ga o'zi ko'chmaydi. Ko'chirish uchun `DATABASE_URL` siz `python manage.py dumpdata videos > data.json`, keyin `DATABASE_URL` bilan `python manage.py loaddata data.json`. `data.json` ichida tokenlar bor, uni commit qilmang.
- Render'da `PROCESSING_ENABLED=0`: "Bo'lish va akkauntlarga yuklash" amali u yerda ishlamaydi va buni xabar qilib aytadi.
- `DJANGO_DEBUG=0` bo'lganda `DJANGO_SECRET_KEY` majburiy; `render.yaml` uni o'zi yaratadi.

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
