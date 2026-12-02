# HLS Cluster — Rivojlantirish Rejasi (PLAN.md)

## 1. Maqsad
`hls-cluster/manager` (Django) tizimini quyidagi imkoniyatlar bilan kengaytirish:
1. **Avtomatik PythonAnywhere akkaunt yaratish**:
   - Vaqtinchalik email (`GuerrillaMail`) orqali ro'yxatdan o'tish, emailni tasdiqlash va API token olish.
   - Username: `ziyodev` + video nomi asosida sodda va yaroqli format (masalan: `ziyodevvideotitle1a2b`, faqat `[a-z0-9]`, max 28 belgi).
   - Parol: standart `@Foydali2001v` (sozlamalar orqali o'zgartirish mumkin).
   - Akkaunt ochilgach avtomatik ravishda `https://github.com/Ziyodullodev/hls-cluster.git` dan Flask node'ni deploy va reload qilish.
2. **Video hajmiga qarab avtomatik taqsimlash**:
   - Video HLS segmentlarga bo'lingandan so'ng umumiy kerakli hajm hisoblanadi.
   - Mavjud faol akkauntlarda joy yetmasa, kerakli miqdorda yangi PythonAnywhere akkauntlari avtomatik yaratiladi (`PA_AUTO_QUOTA_MB = 300 MB` standart), node deploy qilinadi va segmentlar ketma-ket taqsimlanadi.
3. **Ko'p API keyli `cron-job.org` Auto-Reload tizimi**:
   - `cron-job.org` dagi job limiti tufayli **2, 3 yoki undan ko'p API key** (`CronJobAccount`) qo'shish imkoniyati.
   - Har bir API key uchun `max_jobs` limiti belgilanadi; tizim bo'sh joyi bor API key'ni avtomatik tanlaydi (limitga yetsa keyingisiga o'tadi).
   - PythonAnywhere web-ilovalarini **har 1 haftada (7 kun)** yoki **har 2 haftada (14 kun)** avtomatik reload qilib turish:
     - **Lokal rejimda** (`MANAGER_PUBLIC_URL` bo'sh bo'lsa): cron-job.org to'g'ridan-to'g'ri PythonAnywhere reload API'siga (`POST /api/v0/user/<username>/webapps/<domain>/reload/`, `Authorization: Token <api_token>`) so'rov yuboradi.
     - **Public server rejimida** (`MANAGER_PUBLIC_URL` berilsa): cron-job.org Django manager'ning himoyalangan `/api/accounts/<id>/reload/` yoki `/api/autoreload/due/` endpointini chaqiradi.

---

## 2. Arxitektura va Modullar

### Ma'lumotlar bazasi (`manager/videos/models.py`)
- **`Account`** (yangilangan maydonlar):
  - `email`, `password` (standart `@Foydali2001v`), `auto_created`
  - `reload_interval_days` (`7` — har 1 hafta, `14` — har 2 hafta)
  - `last_reload_at`
- **`CronJobAccount`** (yangi model):
  - `name`, `api_key`, `max_jobs` (standart 50), `is_active`, `created_at`
- **`AutoReloadJob`** (yangi model):
  - `account` (OneToOne), `cron_account` (ForeignKey), `job_id`, `interval_days` (`7` / `14`), `target_url`, `enabled`, `last_synced_at`, `last_error`

### Yangi servislar
- `manager/videos/pa_provisioner.py` — GuerrillaMail + PythonAnywhere ro'yxatdan o'tish + API token olish + `deploy_node()`.
- `manager/videos/cronjob_service.py` — `api.cron-job.org` REST API (`Bearer <api_key>`) bilan ishlash, ko'p API keylar o'rtasida yuklamani taqsimlash, 1 yoki 2 haftalik jadval yaratish va o'chirish.

### Mavjud fayllarga o'zgartirishlar
- `manager/videos/services.py` — `allocate(video)` ichida joy yetmaganda `pa_provisioner.provision_account()` ni avtomatik chaqirish (va `AUTO_SETUP_CRONJOB=1` bo'lsa cronjob ulash).
- `manager/videos/admin.py` — `AccountAdmin`, `CronJobAccountAdmin`, `AutoReloadJobAdmin`, qo'lda avto-akkaunt yaratish sahifasi va cronjob ulash actionlari.
- `manager/videos/views.py` & `urls.py` — `/api/accounts/<id>/reload/` va `/api/autoreload/due/` endpointlari.
- `manager/videos/management/commands/reload_due_accounts.py` — muddati kelgan akkauntlarni reload qilish komandasi.

---

## 3. Bajarilish bosqichlari
- [x] **1-bosqich:** `settings.py`, `requirements.txt` va `models.py` ni yangilash
- [x] **2-bosqich:** `pa_provisioner.py` (avtomatik akkaunt ochish va deploy) modulini yozish
- [ ] **3-bosqich:** `cronjob_service.py` (ko'p API keyli cron-job.org integratsiyasi) modulini yozish
- [ ] **4-bosqich:** `services.py` da video hajmiga qarab avtomatik akkaunt ochish va taqsimlashni ulash
- [ ] **5-bosqich:** `admin.py`, `views.py`, `urls.py` va management komandalarni qo'shish
- [ ] **6-bosqich:** Migratsiyalarni yaratish (`makemigrations`, `migrate`) va testlar yozib tekshirish
