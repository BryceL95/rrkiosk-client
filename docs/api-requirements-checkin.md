# Kiosk REST API: requirements from the check-in kiosk

Date: 2026-12-15
For: the rrdev Kiosk REST API (`https://rrdev.brycelongacre.com/kiosk/api/v1`)
Covers the server changes the check-in firmware (pi-kiosk-checkin) is built around:

1. **Passings** for device type `checkin`: `POST /passings/{fileId}` (existing endpoint, new device type).
2. **File uploads** to S3 through the server: `PUT /uploads/signatures/{compDayKey}/{uid}` (new endpoint).
3. **Settings fields** the check-in kiosk reads from the heartbeat (§6), including the new image URLs and theme colours.
4. **Old endpoints** this firmware no longer calls, so they can be retired (§7).

Everything here is written from the kiosk's side: what it sends, what it needs back, and what it does with each reply. The firmware is built to this contract, so the server and the kiosk line up once both are done. Where the shared client (rrkiosk-client) already fixes behavior, that behavior is quoted so the server matches it.

---

## 0. Common rules (already true for logs and heartbeat)

Both endpoints follow the rules the rest of `/kiosk/api/v1` already uses:

| Item | Requirement |
|---|---|
| Transport | HTTPS only, valid certificate (the client never disables verification) |
| Auth | `Authorization: Bearer <device token>` from pairing. The server finds the **account** from the token; the kiosk sends no customer/user ID |
| Identity headers | `X-Device-ID: K-1234`, `X-Device-Type: checkin`, `User-Agent: rrkiosk-checkin/<fw> rrkiosk-client/<ver>` |
| Device check | Token must belong to `X-Device-ID`, else `403 {"error":{"code":"device_mismatch"}}` |
| Error body | `{"error": {"code": "<snake_case>", "message": "<human text>"}}` on every 4xx/5xx |
| Rate limit | `429` with `Retry-After: <seconds>` |
| Client timeouts | connect 5 s, read 15 s. A request that takes longer is retried with the same Idempotency-Key, so the server must finish or roll back cleanly |
| Idempotency | `Idempotency-Key: <uuid4>`. Same key + same body within the retention window → return the **original** reply and store nothing new |
| Key retention | At least **7 days**. A kiosk can sit unplugged in a case between events and resend a pending batch at the next event |

### Status codes the kiosk handles (do not use others)
The client's senders treat replies as follows. A code not in this table is retried with back-off **forever**, which blocks the queue, so please return only these:

| Status | Kiosk behavior |
|---|---|
| `200`, `201`, `202` | Delivered. Removed from the queue |
| `400` | Rejected for good. Moved to a local "failed" file, next item sent. Never retried |
| `401` | Token missing/revoked. Item kept; the kiosk re-pairs, then resends |
| `403 device_mismatch` | Token belongs to another device. Item kept; re-pair |
| `403 capability_denied` | Device type not allowed on this endpoint. Item kept; **sender stops** (see §1.7) |
| `404` (uploads only) | Endpoint not deployed yet. Item kept; retry every 10 min (see §2.7) |
| `413` | Too large. Passings: batch halved and resent. Uploads: moved to "failed" |
| `429` | Wait `Retry-After`, resend |
| `5xx`, network error | Back-off 5 s → 10 s → … → 5 min (±20 % jitter), resend with the **same** Idempotency-Key |

---

## 1. Passings for check-in: `POST /kiosk/api/v1/passings/{fileId}`

### 1.1 Purpose
In Transponder Return (mode 0) and Bulk Check-In (mode 3), every chip the kiosk accepts goes into a **chip file**: one file per bag/box of returned chips, capped at the `TransponderQty` setting. Today the whole file is uploaded only when the operator presses Save File (`/rrPiKiosk/api/tlog/`, no auth), so a bag is lost if nobody presses it or the network is down.

The new firmware streams each chip line as it is accepted through the client's `passings` module (durable disk queue, ordered, batched, idempotent). The server assembles the file. `/rrPiKiosk/api/tlog/` is retired.

### 1.2 What changes on the server
- Allow `X-Device-Type: checkin` on `POST /passings/{fileId}` (today Relay and DualSlalom only). Until this is done the kiosk receives `403 capability_denied`.
- **No RACE RESULT forwarding** for check-in. Store the lines and reply `201`. (`202` is also accepted, but has no meaning for check-in.)
- Store per **(account, device ID, fileId)**. Two kiosks at the same event both write `…_1` files; they must not merge.

### 1.3 fileId
Format from the kiosk: `{CompDayKeySafe}_{n}`

| Part | Rule |
|---|---|
| `CompDayKeySafe` | The `CompDayKey` setting with every character outside `A-Z a-z 0-9 _ -` replaced by `-`, cut to 54 characters. Empty setting → `default` |
| `n` | Bag number on this device for this CompDayKey: 1, 2, 3 … (persisted on the device, so it survives reboots; see the firmware report) |
| Whole | Must match the client's check `^[A-Za-z0-9_-]{1,64}$` |

Example: CompDayKey `HYX-DAL-2026/SAT` → fileId `HYX-DAL-2026-SAT_3`.

The server should keep the original CompDayKey alongside the file: it knows it from the settings it sent this device. If that is awkward, the kiosk also sends it in the `CLOSE` line (§1.4).

### 1.4 Request body
`Content-Type: text/plain; charset=utf-8`. One line per entry, `\n`-separated, 1–500 lines per request, all for the same fileId, in the order they happened. No tabs, no blank lines.

Each line is comma-separated, **version first** so the format can change later:

```
v1,{seq},{utc},{event},{transponder},{bib},{uid},{mode}
```

| Field | Meaning | Example |
|---|---|---|
| `v1` | Line format version | `v1` |
| `seq` | 1-based position of this line in the file. Strictly increasing per fileId, no gaps | `17` |
| `utc` | When the chip was read, UTC, ISO 8601 with milliseconds and `Z` (from the timing box clock) | `2026-12-15T14:03:22.415Z` |
| `event` | `CHIP` (chip added) or `CLOSE` (bag closed by operator) | `CHIP` |
| `transponder` | Chip code. Empty for `CLOSE` | `ZHDCE55` |
| `bib` | Bib from the RACE RESULT lookup, empty if none (always empty in mode 3) | `1043` |
| `uid` | `UIDField` value from the lookup (e.g. Hyrox GUID), empty if none | `a3f1…` |
| `mode` | Kiosk mode when the line was written: `0` or `3` | `0` |

`CLOSE` line: `v1,{seq},{utc},CLOSE,count={number of CHIP lines},cdk={original CompDayKey, commas removed},,{mode}`. It is the last line of the file: the `transponder` position carries the count, the `bib` position the original CompDayKey, `uid` is empty.

```
v1,1,2026-12-15T14:01:05.120Z,CHIP,ZHDCE55,1043,a3f1c2,0
v1,2,2026-12-15T14:01:09.880Z,CHIP,ZHDCE61,,,0
…
v1,251,2026-12-15T15:40:12.004Z,CLOSE,count=250,cdk=HYX-DAL-2026/SAT,,0
```

The kiosk never sends the same transponder twice in one file (it de-duplicates locally), and never more `CHIP` lines than `TransponderQty`.

### 1.5 Server validation and storage
- Reject the **whole batch** with `400` (code `passing_invalid`, message naming the first bad line) when a line doesn't parse, has an unknown version, or has `seq` ≤ 0. The kiosk moves the batch to `passings_failed.txt`; nothing is retried, so only reject what can never succeed.
- **Do not reject** for any of these; accept, store and flag instead:
  - `seq` already stored for this file with identical content → ignore the duplicate line (counts as accepted);
  - `seq` already stored with **different** content → keep both, flag `conflict`;
  - a gap in `seq` (e.g. 1–17, then 19) → store, flag `gap`;
  - lines after `CLOSE`, or a fileId that was closed earlier → store, flag `late`;
  - more `CHIP` lines than `TransponderQty` → store, flag `over_capacity`.
  Rejecting these with a 4xx would send good chip records to the failed file or stall the queue.
- Limits: 500 lines and 64 KB per request; above that `413` (the kiosk halves the batch).
- Keep the file's state: `open` until a `CLOSE` line, then `closed` with its count.

### 1.6 Response
`201 Created`, JSON:

```json
{
  "file_id": "HYX-DAL-2026-SAT_3",
  "accepted": 12,
  "duplicates": 0,
  "line_count": 129,
  "chip_count": 128,
  "state": "open",
  "flags": []
}
```

| Field | Kiosk use |
|---|---|
| `accepted` | Logged |
| `line_count` | Highest stored `seq`. Compared with the local file; a mismatch is shown as "Server count differs" and logged `WARN CHIPFILE_MISMATCH` |
| `chip_count` | Shown next to the local count when the bag is closed |
| `state`, `flags` | Logged when not `open`/empty |

A replayed Idempotency-Key returns this same body.

### 1.7 Before the server change is live
The kiosk queues every line on disk (`passings/passings_queue.txt`, never capped) and keeps writing the local chip file. On `403 capability_denied` the client's sender stops; the firmware restarts it after each successful heartbeat (every 60 s), so once the server allows `checkin` the queue drains on its own without a reboot. A `DeviceStatus` warning `PASSINGS_DENIED` is logged once.

### 1.8 Heartbeat
The kiosk sends the open file in every heartbeat: `POST /heartbeat` body `"fileID": "HYX-DAL-2026-SAT_3"` (already supported by `api.heartbeat(ip, file_id=…)`). Useful for a dashboard column "current bag". No change needed if the server already stores `fileID` for Relay.

### 1.9 What the dashboard / server should offer (not used by the kiosk)
For your planning only: list of chip files per event/device with state, count and flags; download as `.txt` (one chip per line, same as today's file) and `.csv` (all fields).

---

## 2. File upload: `PUT /kiosk/api/v1/uploads/signatures/{compDayKey}/{uid}`

### 2.1 Purpose
In mode 0 with `Signature = "sig"`, the participant signs on screen before the chip return is recorded. Today the kiosk uploads the PNG to S3 bucket `rpi-kiosk-bucket` with boto3 and AWS keys stored on every device, inside the scan. The new firmware saves the PNG locally, queues it, and a background sender uploads it here. The server writes it to S3. **No AWS credentials on devices.**

The route is generic (`/uploads/{kind}/…`) so other kinds (e.g. transponder kiosk scan images) can be added later; check-in only uses `signatures`.

### 2.2 Path
| Part | Rule |
|---|---|
| `compDayKey` | Same `CompDayKeySafe` as §1.3 (`^[A-Za-z0-9_-]{1,64}$`) |
| `uid` | Value of the `UIDField` from the RACE RESULT lookup, made safe the same way, 1–64 characters. If the participant has no UID, the kiosk uses the bib prefixed `bib-` (e.g. `bib-1043`) |

### 2.3 Request
```
PUT /kiosk/api/v1/uploads/signatures/HYX-DAL-2026-SAT/a3f1c2
Authorization: Bearer …
X-Device-ID: K-1234
X-Device-Type: checkin
Content-Type: image/png
Content-Length: 18342
Idempotency-Key: 6b0e…
X-Content-SHA256: 9f2c…(hex of the body)
X-Captured-At: 2026-12-15T14:03:24.900Z
X-Transponder: ZHDCE55
X-Bib: 1043
X-Comp-Day-Key: HYX-DAL-2026/SAT
```
- Body: the raw PNG. The kiosk sends 8-bit grayscale, 1004×510 or smaller, typically 10–60 KB.
- `X-Captured-At`, `X-Transponder`, `X-Bib`, `X-Comp-Day-Key` (original, unsanitized, percent-encoded if needed): metadata to store with the object. `X-Bib` may be empty.

### 2.4 Server validation
| Check | Reply if it fails |
|---|---|
| Device type allowed (`checkin` for `signatures`) | `403 capability_denied` |
| `Content-Type` is `image/png` and the body starts with the PNG signature | `400 invalid_image` |
| Body ≤ **2 MB** | `413 too_large` |
| SHA-256 of the body equals `X-Content-SHA256` | `400 checksum_mismatch` |
| Path parts match the patterns in §2.2 | `400 invalid_path` |

Please don't use `415` or `422`: the kiosk does not know them (§0).

### 2.5 Storage
- Bucket `rpi-kiosk-bucket`, object key **`signatures/{compDayKey}/{uid}.png`**, exactly as today. The kiosk writes this same string into the RACE RESULT field `ReturnSignature` at scan time (before the upload finishes), so it must not change.
- **Overwrite allowed:** a participant can return again and sign again. A `PUT` to an existing key replaces it; keep the previous one (S3 versioning or a `…/{uid}.{timestamp}.png` copy) rather than rejecting.
- Same Idempotency-Key replayed → original reply, no new version.
- Store the metadata headers, device ID and account with the object (S3 object metadata or a database row).
- Bucket private; server-side encryption on. Reading signatures is the dashboard's job, not the kiosk's.

### 2.6 Response
`201 Created` for a new object, `200 OK` when an existing key was replaced:

```json
{
  "key": "signatures/HYX-DAL-2026-SAT/a3f1c2.png",
  "size": 18342,
  "sha256": "9f2c…",
  "replaced": false
}
```
The kiosk checks `sha256` matches what it sent, then deletes its local queued copy (the PNG stays in `signatures/` on the device until the event folder is cleared). On a mismatch it keeps the file and logs `WARN UPLOAD_FAILED`.

### 2.7 Before the endpoint is live
`404` means "not deployed yet": the kiosk keeps every PNG queued in `uploads/` and retries every 10 minutes. Scanning is never blocked. When the endpoint goes live, the backlog uploads in capture order without any kiosk update. The `ReturnSignature` key in RACE RESULT is already correct, so nothing needs fixing afterwards.

---

## 3. Optional: capabilities in `GET /device`
Not required, but it would let the kiosk show the right status instead of guessing from `403`/`404`:

```json
{ "...": "...", "capabilities": ["heartbeat", "logs", "passings", "uploads:signatures"] }
```
If present, the kiosk only starts a sender whose capability is listed and shows "Bag upload not enabled for this account" otherwise. If absent, it behaves as in §1.7 and §2.7.

---

## 4. Client side (for reference)
- **Passings:** no rrkiosk-client change needed. `passings.record_passing(file_id, line)` and `PassingSender` already implement §0 and §1.
- **Uploads:** a new module in rrkiosk-client **v1.1.0**, `rrkiosk.uploads`:
  - `api.upload(kind, path_parts, body, headers, idempotency_key)` → `PUT /uploads/{kind}/{…}` using the shared session, timeouts and error classes;
  - `uploads.configure(queue_dir=…)`, `uploads.record_upload(kind, path_parts, file_path, meta)` (copies the file + a JSON sidecar with its Idempotency-Key, fsync'd), `uploads.UploadSender` thread with the reply handling in §0 and §2.7, `uploads.queue_length()`.
  - Tests against the mock server in `tests/test_rrkiosk.py`: 201, 200 replace, replayed key, 400 → failed, 404 → slow retry, 413, 429, 5xx back-off, reboot mid-send.
- Check-in pins rrkiosk-client v1.1.0 with `bash rrkiosk/scripts/bump.sh v1.1.0`.

## 5. Test checklist for the server
- [ ] `checkin` token can `POST /passings/{fileId}`; Relay/DualSlalom behavior unchanged.
- [ ] Same Idempotency-Key + body twice → one copy stored, same reply.
- [ ] Two devices, same fileId → two separate files.
- [ ] Duplicate seq, gap, late line, over capacity → `201` with the right `flags`.
- [ ] Bad line → `400 passing_invalid`; 501 lines → `413`.
- [ ] `line_count` / `chip_count` correct after `CLOSE`.
- [ ] `PUT` signature → object at `signatures/{cdk}/{uid}.png` with metadata; second `PUT` → `200`, `replaced: true`, previous version kept.
- [ ] Wrong checksum, not a PNG, > 2 MB, bad path → `400`/`400`/`413`/`400`.
- [ ] Non-`checkin` device type on `/uploads/signatures` → `403 capability_denied`.
- [ ] Revoked token → `401` on both endpoints.

---

## 6. Settings fields for device type `checkin`
Returned in `settings` by `POST /heartbeat` and `GET /settings` (ETag/304 as today). All values are strings, as today. The kiosk validates each one and falls back to the default with a `WARN SETTINGS_INVALID` log instead of failing.

**New**

| Field | Type / format | Default on the kiosk | Notes |
|---|---|---|---|
| `LoopPower` | integer 1–100 (percent) | `20` | Sent to the USB box as hex (`CONFSET;08;{hex}`); applied without a reconnect |
| `TransponderAssignedField` | RACE RESULT field name | `Transponder1` | Already used by the device copy `kiosk.py` |
| `BackgroundImageURL` | HTTPS URL, PNG/JPEG, ideally 1024×600, ≤ 5 MB | empty: plain `BGColor` | Fetched without a token; cached on the device by ETag |
| `EventLogoURL` | HTTPS URL, PNG (transparent) or JPEG, ≤ 5 MB | empty: no logo | Same name as the transponder kiosk; fitted into 560×88 |
| `BGColor` | `#rrggbb` | `#000000` | Same name as transponder |
| `FGColor` | `#rrggbb` | `#1a1a1a` | Panel fill; same name as transponder |
| `TextColor` | `#rrggbb` | `#ffffff` | Same name as transponder |
| `BtnColor` | `#rrggbb` | `#ffffff` | Same name as transponder |
| `BtnTextColor` | `#rrggbb` | `#000000` | Same name as transponder |
| `CardsVisible` | `0` / `1` | `1` | `0` when the background artwork already draws the panels |

For image hosting, the simplest option is a dashboard upload that stores the file in S3 under a public-read prefix (e.g. `kiosk-assets/{account}/…`) and fills in the URL. Serve images with an `ETag` (S3 does) so the kiosk's cache check is a cheap `304`.

**Unchanged** (still read): `EventName`, `Mode` (`0`, `1`, `3`, `4`), `ListApiKey`, `UpdateApiKey`, `UIDField`, `TransponderField`, `TimestampField`, `KioskIDField`, `Sponsor`, `CompDayKey`, `TransponderQty`, `Signature`, `DisplayResetInterval`, `LoopChannel`, `LoopID`.

**Removed** (no longer read; can be dropped from the check-in form): `StyleProfile` (replaced by the image and colour fields), `PresenterUrl` (mode 2 removed). Modes `2` and `9` are no longer valid for check-in; the kiosk shows "Unsupported mode" if it receives them.

Please keep `ListApiKey` and `UpdateApiKey` out of any server logs; the kiosk never logs their values.

## 7. Old endpoints this firmware stops calling
The new check-in firmware talks to `https://rrdev.brycelongacre.com/kiosk/api/v1` only (plus RACE RESULT's own API and the image URLs from §6). It never calls:

| Old endpoint | Replaced by |
|---|---|
| `GET /kioskstatus/` | `POST /kiosk/api/v1/heartbeat` |
| `GET /kiosk/users/{userId}/device/{deviceId}/settings` | `GET /kiosk/api/v1/settings` (not used in normal operation) |
| `POST /rrPiKiosk/api/log/` | `POST /kiosk/api/v1/logs` |
| `POST /kiosklogs/` | `POST /kiosk/api/v1/logs` |
| `POST /rrPiKiosk/api/tlog/` | `POST /kiosk/api/v1/passings/{fileId}` (§1) |
| Direct S3 upload from the device | `PUT /kiosk/api/v1/uploads/signatures/{cdk}/{uid}` (§2) |

To retire them: log each hit on an old endpoint with `deviceID`, `type` and `fw`; show "devices still on old endpoints" on the dashboard; after no `type=checkin` hits for ~30 days, answer `410 Gone` for check-in; remove the endpoints once presenter and transponder (which still use `/kioskstatus/` while unpaired) no longer need them.

### Log codes the new firmware sends
For dashboard filters, `POST /logs` lines from check-in use these `log_code` values: `BOOT`, `PAIRED`, `TOKEN_REVOKED`, `SETTINGS_CHANGED`, `SETTINGS_INVALID`, `USB_BOX_CONNECTED`, `USB_BOX_CHANGED`, `USB_BOX_CONFIG`, `USB_BOX_CONFIG_FAILED`, `USB_BOX_MISSING`, `USB_BOX_POWERLOSS_FAILED`, `CHECKIN_RETURNED`, `CHECKIN_NOT_ASSIGNED`, `CHECKIN_FILE_FULL`, `CHECKIN_UPDATE_FAILED`, `SPONSOR_VISIT`, `SPONSOR_NOT_ASSIGNED`, `CHIP_CHECK_OK`, `CHIP_CHECK_NOT_ASSIGNED`, `BULK_LOGGED`, `CHIPFILE_CLOSED`, `CHIPFILE_MISMATCH`, `SIGNATURE_SAVED`, `UPLOAD_FAILED`, `PASSINGS_DENIED`, `IMAGE_FAILED`, `RR_API_FAILED`, `STATUS_OK`, `STATUS_CLEARED`. `details` is compact JSON or `key=value` pairs, never containing API keys or the token.
