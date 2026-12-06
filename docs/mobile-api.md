# Mobile client API integration

This guide is the backend contract for the mobile client and AI coding assistants integrating it.

## Server and authentication

- **Base URL:** `https://videos.ziyodev.uz`
- **API prefix:** `/api/v2/`
- **Format:** JSON (`Content-Type: application/json`) unless an endpoint says otherwise.
- Except for session creation and the presigned R2 `PUT`, send `Authorization: Bearer <access_token>`.
- Do not embed the v1 `X-API-Key` in the mobile application. It is a server-side integration key, not a mobile-user credential.

On the first app launch, call `POST /api/v2/session/` once and securely persist both `user_id` and `access_token`. The `user_id` identifies the profile; only the separate bearer token authorizes requests. Never put the token in a URL or log it. There is no password login or account recovery yet, so clearing app storage loses access to that guest profile, its history, likes, and uploads.

### Create a guest profile

`POST /api/v2/session/` — no authorization required; empty body.

```json
{
  "user_id": "60e519f5-f5ef-4efb-8909-1edc327342e1",
  "access_token": "one-time-secret-returned-by-server",
  "profile": {
    "user_id": "60e519f5-f5ef-4efb-8909-1edc327342e1",
    "first_name": "",
    "last_name": "",
    "email": "",
    "email_verified": false,
    "phone": "",
    "can_upload": false
  }
}
```

The token is returned only at session creation. Store it in platform secure storage (Keychain/Android Keystore); do not request a new session on every app launch. If the server responds `401`, the token is no longer valid. Creating another guest profile does not restore the old profile's data.

## Profile and email verification

`GET /api/v2/profile/` returns `{"profile": {...}}`. Update profile fields with `PATCH /api/v2/profile/`:

```json
{
  "first_name": "Ali",
  "last_name": "Aliyev",
  "email": "ali@example.com",
  "phone": "+998901234567"
}
```

All fields are optional strings. Email changes reset its verified status. A phone number is currently stored as profile information only; SMS verification is not implemented.

Email verification sequence:

1. `POST /api/v2/profile/email/send/` — sends a 6-digit code to the profile email.
2. `POST /api/v2/profile/email/verify/` with `{"code":"123456"}`.

Codes expire after 10 minutes, can be attempted at most 5 times, and a new code can be requested once per 60 seconds. A verified email sets `profile.email_verified` and `profile.can_upload` to `true`. Upload requires this state. Production must configure `EMAIL_HOST`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, and `DEFAULT_FROM_EMAIL`; DEBUG uses Django's console email backend.

## Feed, search, and video data

`GET /api/v2/feed/?kind=home|shorts|all&q=<title>&category=<category>&page=1&page_size=20`

- Every feed request requires bearer authorization.
- `kind` defaults to `home`: ready, public, non-Shorts videos.
- `kind=shorts`: ready, public Shorts.
- `kind=all`: ready, public videos of either type.
- `q` searches the title; `category` filters by category.
- `page_size` defaults to 20 and has a maximum of 50.

The response contains `count`, `page`, `page_size`, and `results`. Each video object has this shape:

```json
{
  "uid": "a1b2c3d4e5f6",
  "title": "Video title",
  "description": "Description",
  "category": "Education",
  "language": "uz",
  "tags": ["learning"],
  "visibility": "public",
  "duration_seconds": 54.2,
  "is_short": true,
  "view_count": 120,
  "like_count": 8,
  "liked": false,
  "status": "ready",
  "thumbnail_url": "https://videos.ziyodev.uz/api/v2/videos/a1b2c3d4e5f6/thumbnail/",
  "watch_url": "https://videos.ziyodev.uz/watch/a1b2c3d4e5f6/",
  "playlist_url": "https://videos.ziyodev.uz/v/a1b2c3d4e5f6/index.m3u8",
  "owner": {
    "user_id": "60e519f5-f5ef-4efb-8909-1edc327342e1",
    "name": "Ali Aliyev"
  },
  "created_at": "2026-12-04T10:30:00+05:00"
}
```

Some values may be `null` before processing finishes. Shorts are assigned by the server after probing the uploaded media. By default a video becomes a Short when it is portrait (rotation metadata of phone recordings is respected) and no longer than 60 seconds. The uploader may override this with the optional `is_short` upload field (see below).

`GET /api/v2/videos/<uid>/` returns `{"video": <video object>}`. Public videos appear in feeds. `unlisted` videos are omitted from feeds and are accessible by their URL; they are not private storage.

For playback, use `playlist_url` with an HLS-capable player. The playlist and its segments are served through the existing video nodes. `thumbnail_url` requires the bearer header; it may respond with the JPEG itself or redirect to a short-lived R2 URL.

## Watch history and likes

After playback starts, call `POST /api/v2/videos/<uid>/watch/` with the latest whole-second position:

```json
{"progress_seconds": 34}
```

The server stores one history record per user/video, updates its playback position, and increments `view_count` only on the first recorded view from that user. Position is clamped to the known duration.

`GET /api/v2/history/?page=1` returns up to 30 history records per page. Each result contains `video`, `progress_seconds`, and `watched_at`.

- `POST /api/v2/videos/<uid>/like/` likes a video; repeated requests are safe.
- `DELETE /api/v2/videos/<uid>/like/` removes the like; repeated requests are safe.

Both return `{"liked": true|false, "like_count": <number>}`.

## Uploading a video (500 MB maximum)

The v2 mobile upload is a direct-to-R2 flow; do not send a 500 MB file through Django multipart. The user must have `profile.can_upload == true`. Supported filename extensions are `.mp4`, `.mov`, `.m4v`, `.webm`, and `.mkv`.

1. Request an upload URL:

   `POST /api/v2/videos/upload/`

   ```json
   {
     "filename": "lesson.mp4",
     "size_bytes": 125829120,
     "title": "Lesson",
     "description": "A short lesson",
     "category": "Education",
     "language": "uz",
     "tags": ["lesson", "uzbek"],
     "visibility": "public",
    "is_short": true
   }
   ```

   `title` may be omitted and will default to the filename without extension. Other metadata is optional. Limits: title 200 characters, description 5,000, category 100, language 10, and at most 20 tags of 32 characters each. `visibility` is `public` (default) or `unlisted`. `is_short` is optional: `true` publishes the video as a Short when it is at most 180 seconds long (orientation is not checked), `false` always publishes it as a regular video, and omitting it or sending `null` lets the server decide automatically.

   Response (`201`) includes the created `video`, `upload.method`, `upload.url`, `upload.headers`, and `process_url`. Presigned URLs expire after 3,600 seconds.

2. Upload the raw file bytes to the returned `upload.url` using the returned method and headers. For example:

   ```http
   PUT <upload.url>
   Content-Type: application/octet-stream

   <raw video bytes>
   ```

   This R2 request does **not** use the app bearer token. Do not JSON-encode or base64-encode the file.

3. After the R2 `PUT` succeeds, call the returned `process_url` with `POST` and the bearer header. A `202` means background processing started.

4. Poll `GET /api/v2/videos/<uid>/` every few seconds until `status` becomes `ready` or `error`. While the video is not ready, only its owner can read it, and the response adds `"processing": {"done": 493, "total": 761}` — uploaded HLS segments out of the total (both `0` until segmenting starts). When ready, use `playlist_url` for playback. The original source is normally removed from R2 after successful processing.
5. Uploads from the app are moderated when the admin enables it: the video object carries `"moderation": "pending" | "approved" | "rejected"`. A `pending` video is sent to the admins' Telegram bot with a preview link once it is `ready`; until an admin approves it, only its owner can see it (it is excluded from the feed, Shorts, likes and history of other users). `rejected` videos stay hidden.

If the R2 upload fails or the user cancels it, call `DELETE /api/v2/videos/<uid>/` (bearer required, owner only). It removes the unprocessed upload and its R2 object (`{"deleted": true}`); a video that is processing or ready returns `409`. Uploads that are never processed are also removed automatically about two hours after creation.

Both the declared and actual R2 object sizes are checked against `VIDEO_API_MAX_UPLOAD_MB` (default 500). An oversized object is rejected at processing time and the server attempts to remove it from R2. If the R2 upload fails, do not call the processing endpoint; the presigned URL can be requested again by creating a new upload.

## Response errors and deployment

Errors use JSON such as `{"error":"..."}`. Common status codes:

- `400`: invalid JSON or field value.
- `401`: missing/invalid bearer token.
- `403`: email verification required for upload.
- `404`: video is missing or not visible to this user.
- `409`: invalid operation (for example, upload not yet present in R2).
- `413`: file exceeds the configured upload maximum.
- `429`: email OTP rate/attempt limit.
- `502` / `503`: R2, email, or processing service unavailable/configuration error.

The Render service must accept `videos.ziyodev.uz` in `DJANGO_ALLOWED_HOSTS`; the repository's `render.yaml` sets this host and `MANAGER_PUBLIC_URL=https://videos.ziyodev.uz`. Run migrations through the deployment command before serving requests. Configure R2 credentials and keep `PROCESSING_ENABLED=1`; the processing server needs ffmpeg and ffprobe.

## Google / Apple orqali kirish

`POST /api/v2/auth/social/` (Bearer — joriy mehmon token)

```json
{"provider": "google" | "apple", "id_token": "<JWT>", "first_name": "", "last_name": ""}
```

Server tokenni provayderning JWKS kalitlari bilan tekshiradi (`aud` — `GOOGLE_CLIENT_IDS` /
`APPLE_CLIENT_IDS`, standart `uz.tomosha.tomosha`). Shu Google/Apple akkaunti yoki tasdiqlangan
email boshqa profilda bo'lsa, javobda `switched: true`, `user_id` va yangi `access_token` keladi —
ilova tokenni almashtiradi. Aks holda joriy profil bog'lanadi va email tasdiqlangan hisoblanadi.
Token yaroqsiz bo'lsa `400` (401 emas — u sessiya yaroqsizligini bildiradi).

## Obunalar (follow)

| So'rov | Javob |
|---|---|
| `GET /api/v2/users/<user_id>/` | `{"channel": {user_id, name, avatar_url, is_me, follower_count, video_count, following}}` |
| `POST /api/v2/users/<user_id>/follow/` | `{"following": true, "follower_count": n}` — o'ziga obuna bo'lib bo'lmaydi (400) |
| `DELETE /api/v2/users/<user_id>/follow/` | `{"following": false, "follower_count": n}` |
| `GET /api/v2/following/` | `{"results": [channel + latest_video_at]}` — eng so'nggi video yuklagani birinchi |
| `GET /api/v2/feed/?kind=all&following=1` | Obuna bo'lingan kanallar videolari |
| `GET /api/v2/feed/?kind=all&owner=<user_id>` | Bitta kanal videolari |

## STT: "Ovoz bilan yordam bering" (tekshirish va o'qib berish)

Ma'lumot dataset serverida (stt.ziyodev.uz) saqlanadi. Backend faqat ko'prik: API kaliti, `user` (`tomosha:<user_id>`) va `trusted` (faqat ilova admini) ni o'zi qo'yadi, ilovadan kelganiga ishonmaydi. Email va telefon yuborilmaydi. Hamma endpoint `Authorization: Bearer <access_token>` talab qiladi.

| So'rov | Javob |
|---|---|
| `GET /api/v2/stt/me/` | `{review_queue, prompts_total, prompts_done, recordings, recordings_approved, approved_minutes, tags, user: {reviewed, recorded, recorded_sec, skipped, recordings_approved, recordings_rejected}, consent: {agreed, agreed_at}, is_admin}` |
| `POST /api/v2/stt/consent/` `{"agree": true\|false}` | `false` — rozilik qaytariladi, serverdagi yozuv va javoblar o'chiriladi: `{"agreed": false, "deleted_recordings": 4}` |
| `GET /api/v2/stt/review/next/` | `{"item": {"id", "audio_url", "audio_url_m4a", "sec", "text", "origin", "question", "votes"} \| null, "left", "message"?}`. Bo'lak 10 daqiqa shu foydalanuvchiga band. Audio havolalari imzoli, 3 soat amal qiladi; iPhone — `audio_url_m4a`. |
| `POST /api/v2/stt/review/{id}/` `{"action": "correct"\|"fix"\|"bad"\|"skip", "text"?}` | `{"result": "voted"\|"approved"\|"rejected"\|"disputed"\|"skipped"\|"already_done", "stats"}`. `fix` uchun `text` shart. |
| `GET /api/v2/stt/read/next/?tag=` | `{"prompt": {"id", "text", "tag", "recorded"} \| null, "left", "message"?}` — rozilik kerak. |
| `POST /api/v2/stt/read/{id}/` multipart `audio` | `201 {"id", "sec", "stats"}`. Istalgan format, ≤ 5 MB, 0.7–30 s. Rozilik kerak. |
| `POST /api/v2/stt/read/{id}/skip/` | `{"result": "skipped"}` |
| `POST /api/v2/stt/prompts/` `{"texts": [..] yoki "ko'p qatorli matn", "tag"?}` | `{"added", "total"}` — ilova admini (yoki `STT_APP_ALL_USERS=1`). |

Xatolar `{"error": code, "message": "o'zbekcha matn"}` — `message` ni foydalanuvchiga ko'rsating:

- `403 consent_required` — o'qib berishdan oldin rozilik oynasini ko'rsating;
- `403 blocked` — admin chetlatgan (`AppUser.stt_blocked`);
- `409 already_voted` / `already_recorded`, `403 own_recording`, `422 no_speech` / `bad_length`, `413 too_large`;
- `429 rate_limited` — minutiga 30 tadan ortiq javob/yozuv;
- `502 unavailable` — dataset serveri javob bermadi.

Har bir javob, yozuv va qo'shilgan gaplar `SttCrowdAction` jurnalida saqlanadi (Django admin). Akkaunt o'chirilsa, serverdagi yozuvlari ham o'chiriladi.
