# Tomosha worker — do'stlar uchun qo'llanma

Worker — videolarni HLS bo'laklarga ajratadigan kichik server. Bosh server
(videos.ziyodev.uz) navbatdagi videoni beradi, worker uni ffmpeg bilan bo'lib
Cloudflare R2'ga yuklaydi. Worker qancha ko'p bo'lsa, videolar shuncha tez chiqadi.

**Sizdan nima ketadi:** Render'dagi bitta bepul Web Service (oyiga 750 soatlik
bepul limitning taxminan hammasi). Hech qanday karta yoki to'lov kerak emas.

**Sizning serveringizga nima beriladi:** faqat ikkita qiymat — bosh server manzili va
shu worker uchun maxsus token. Baza, R2 yoki boshqa parollar berilmaydi. Token faqat
"menga ish ber / natijani qabul qil" uchun ishlaydi va admin uni istalgan payt o'chira oladi.

## 1. Admin'dan token oling

Admin (loyiha egasi) sizga `WORKER_TOKEN` beradi. U shunday yaratiladi:

- admin panel → **Workers** → **Add** → nom yozing (masalan, `ali-render`) → Save;
  token sahifaning tepasida **bir marta** ko'rinadi;
- yoki serverda: `python manage.py create_worker ali-render`.

Tokenni hech kimga ko'rsatmang va gitga yozmang. Yo'qolsa, admin **Rotate token**
(«Yangi token berish») bilan yangisini beradi (eskisi darhol ishlamay qoladi).

## 2. Render'da Web Service oching

1. https://dashboard.render.com → **New** → **Web Service**.
2. **Public Git Repository** ni tanlang va manzilni kiriting:
   `https://github.com/fauirguasziyodev32/hls-cluster`
3. Sozlamalar:

   | Maydon | Qiymat |
   |---|---|
   | Name | `tomosha-worker-<ismingiz>` |
   | Language / Runtime | **Python 3** |
   | Branch | `main` |
   | Root Directory | *(bo'sh qoldiring)* |
   | Build Command | `pip install -r worker/requirements.txt` |
   | Start Command | `python worker/worker.py` |
   | Instance Type | **Free** |

4. **Environment Variables** bo'limiga qo'shing:

   | Key | Value |
   |---|---|
   | `MANAGER_URL` | `https://videos.ziyodev.uz` |
   | `WORKER_TOKEN` | admin bergan token (`wk_...`) |
   | `PYTHON_VERSION` | `3.12.7` |

5. **Advanced → Health Check Path**: `/healthz`.
6. **Deploy Web Service**.

Bir necha daqiqadan so'ng `https://<servis-nomi>.onrender.com/healthz` ochilsa,
shunga o'xshash javob ko'rinadi:

```json
{"status": "ish kutmoqda", "job": null, "jobs_done": 0, ...}
```

`"status": "sozlanmagan: ..."` chiqsa — qaysi qiymat yetishmayotgani yozilgan bo'ladi.
`"bosh serverga ulanib bo'lmadi"` — token noto'g'ri yoki admin worker'ni o'chirgan.

## 3. Uxlab qolmasligi uchun cron

Bepul Render servisi 15 daqiqa so'rov kelmasa uxlaydi. https://cron-job.org da
(bepul) yangi cron job oching:

- URL: `https://<servis-nomi>.onrender.com/healthz`
- Har **10 daqiqada**.

Bo'ldi. Worker o'zi ish so'rab turadi; admin panelda (Workers) sizning worker'ingiz
«Onlayn» belgisi va nechta video ishlagani ko'rinadi.

## Savollar

**Serverim yoki hisobim xavf ostida emasmi?** Worker faqat bosh serverga va R2'ga
(bosh server bergan bir martalik havolalar orqali) murojaat qiladi. Unda sizning
hisobingizdan boshqa hech narsa ishlatilmaydi.

**Video ishlanayotganda worker o'chib qolsa-chi?** Bosh server 10 daqiqa xabar
olmasa, videoni boshqa worker'ga beradi. Hech narsa yo'qolmaydi.

**Yangilash kerakmi?** Render'da **Manual Deploy → Deploy latest commit** bosilsa,
eng so'nggi versiya o'rnatiladi. Auto-Deploy yoqilgan bo'lsa, o'zi yangilanadi.

**To'xtatmoqchiman.** Render'da servisni Suspend/Delete qiling va admin'ga ayting —
u token'ni o'chiradi.
