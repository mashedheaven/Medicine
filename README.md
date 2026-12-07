# MedPi — a photo-first home medicine cabinet

MedPi runs on a Raspberry Pi and keeps a shared inventory of your household's medicines.
Anyone on your Wi-Fi opens it on their phone, snaps a photo of a box or strip, and MedPi
reads the **name, strength and expiry date**. It then tracks every pack, warns about
**expired and soon-to-expire** medicines and **low stock**, and puts reminders in your
phones' calendars.

Everything runs on the Pi: photos, OCR and data never leave your home unless you switch on
an internet notification channel. No per-person app installs, no accounts.

> MedPi tracks which medicines you have and their printed dates. It does **not** give medical
> advice. Dates read from photos can be wrong — check the pack and leaflet, and ask a pharmacist
> or doctor before taking any medicine.

## Features

**Capture: a confirm-first cascade.** MedPi never saves a date you haven't confirmed.
1. **2D barcodes first.** A GS1 DataMatrix or Digital Link QR code carries the exact expiry and batch (decoded offline with zxing-cpp). Free-text QR payloads, like India's Schedule H2 codes, are read too.
2. **OCR on the photo** (RapidOCR PP-OCRv4 or Tesseract), retrying sideways orientations when needed.
3. **Focus pass.** MedPi crops around the "EXP" label, enlarges it, and reads it again three ways: raw, with CLAHE contrast, and with dot-joining for dot-matrix print. Readings that agree raise confidence.
4. **Ranked chips.** You tap the right date. A confident date (agreeing readings, or a barcode) is preselected but still needs one tap. Ambiguous `03/04/27` shows **both** readings, preferring day-first unless the pack looks US-made (NDC, "Rx only", a US address, a US GTIN).
5. **Hard photo?** Draw a box around the date and MedPi re-reads just that area. Optionally, ask a vision model on your Mac (it only transcribes text; MedPi's own rules turn that text into a date).
6. Or type the date, or tap **No date on the pack**. The Save button stays disabled until one of these happens.

**Date rules for medicine packs:**
- Month-only dates mean the **end of that month** (as HSA and USP define it) and are shown as "Mar 2027".
- EXP is told apart from MFG/MFD/PKD, including table layouts and sideways side panels. EXP must come after MFG, and a span outside 6–60 months is flagged.
- "Shelf life 36 months" / 保质期36个月 next to a manufacturing date gives a **computed** expiry, labelled as such.
- Labels in English, Chinese (有效期至, 失效日期, 生产日期, 批号), Japanese (使用期限), Malay (*Tarikh luput*, *Mac*, *Ogos*…) and several European languages.
- Prices (M.R.P., Rs., S$, RM) are never taken for dates. Plausibility window: today −3 to +6 years.

**Other fields:** name, strength, form, pack size, batch and maker. Names already in your cabinet are matched first, then barcodes you've saved before, then (optionally) an imported product register such as Singapore HSA's.

**Privacy:** patient names and NRIC/FIN numbers on clinic dispensing labels are detected, kept out of all text, and **blurred in the saved photo**. Photos are re-encoded without EXIF or GPS data.

**Inventory**
- Medicines with individual packs: quantity, expiry with its precision and source (barcode, photo, typed, computed), batch, manufacturing date, price and photos.
- **Opened packs:** set "use within N days of opening" (eye drops, insulin, some liquids). The pack's real expiry becomes `min(printed expiry, opened + N days)`. Typical leaflet values are pre-filled for you to check, never as advice.
- Storage hints: "2–8 °C" on the pack suggests your Fridge location.
- Locations and people (adults, children, pets), symptom search ("headache" finds *pain*), one-tap "log use", and "Threw it away" or "Replaced it" right from the alert. Each pack keeps a history.

**Reminders**
- An **iCal feed**: subscribe once on each phone and reminders appear in the phone's own calendar, 60 days before expiry and on the day.
- A weekly digest (or daily, only when something is new) via ntfy, Home Assistant, Telegram, email, or any of 100+ services through **Apprise**.
- The dashboard shows expired, expiring, low-stock and undated packs.

**Data:** CSV export, a printable list for the doctor, full backups with nightly rotation, a QR sticker for the cabinet door, and a REST API with docs at `/api/docs`.

**Measuring the scanner:** every save records what was proposed against what you confirmed. `medpi eval` reports top-1/top-3 accuracy and the false-confident rate; `medpi bench` measures latency and memory on your Pi.

## Quick start (Mac or Linux, for development)

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -e ".[ocr,barcode,heic,notify,dev]"
```

```bash
.venv/bin/medpi demo
```

```bash
.venv/bin/medpi serve --port 8000
```

Open http://localhost:8000. The `demo` step loads sample medicines; skip it to start empty.

## Install on a Raspberry Pi

Use **64-bit Raspberry Pi OS Lite** (Bookworm or Trixie). A **Pi 5 with 4 GB+** is the sweet
spot for on-Pi OCR; a Pi 4 with 2 GB+ works. Boot from an **SSD** (NVMe or USB) rather than
an SD card if you can. A 32-bit OS falls back to Tesseract. You don't need an AI accelerator
for this.

```bash
git clone <your copy of this repo> medpi && cd medpi
```

```bash
sudo deploy/install.sh --hostname medpi
```

This installs Tesseract and avahi, creates a `medpi` service user, puts the app in
`/opt/medpi`, keeps data in `/var/lib/medpi` and settings in `/etc/medpi/medpi.env`, starts a
hardened systemd service on port 80, and advertises `http://medpi.local`.

**Measure first (Phase 0).** Photograph a dozen of your own packs, then check speed and memory on the Pi:

```bash
/opt/medpi/venv/bin/medpi bench photos/*.jpg
```

### Make it easy for the family

- `.local` names work on iPhones; Android support varies by version and vendor. Add a DNS record in your router (or AdGuard Home/Pi-hole), and print the **QR sticker** from Settings → Your data for the cabinet door.
- **Trusted HTTPS with no per-phone setup** (recommended): a domain you own plus a Let's Encrypt certificate via DNS-01, with the name pointing at the Pi's LAN address. See [deploy/Caddyfile](deploy/Caddyfile). HTTPS also unlocks "install as app". Avoid mkcert/local CAs for family phones: each phone needs a profile installed and trusted.
- For remote access, use Tailscale or WireGuard. Never forward a port.

### Docker (alternative)

```bash
docker buildx build --platform linux/arm64 -t medpi:latest --load .
```

```bash
docker save medpi:latest | ssh pi@medpi.local docker load
```

Copy `docker-compose.yml` to the Pi and run `docker compose up -d`.

## Configuration

Settings are environment variables (see [.env.example](.env.example)). Household preferences
(warning window, low-stock %, date order, digest schedule, currency) are on the **Settings** page.

| Variable | Default | What it does |
|---|---|---|
| `MEDPI_DATA_DIR` | `data` | database, photos, backups |
| `MEDPI_ACCESS_CODE` | *(empty)* | require a household code |
| `MEDPI_OCR_ENGINE` | `auto` | `rapidocr`, `tesseract` or `none` |
| `MEDPI_REDACT` | `true` | blur patient name / NRIC in saved photos |
| `MEDPI_VLM_URL` / `MEDPI_VLM_MODEL` | *(off)* / `qwen2.5vl:7b` | "Ask the Mac" fallback (Ollama) |
| `MEDPI_APPRISE_URLS` | *(empty)* | Apprise notification URLs |
| `MEDPI_NTFY_URL`, `MEDPI_WEBHOOK_URL`, `MEDPI_TELEGRAM_*`, `MEDPI_SMTP_*` | | direct channels |
| `MEDPI_BACKUP_TIME` / `MEDPI_BACKUP_KEEP` | `03:30` / `14` | nightly DB backup |

### The "Ask the Mac" fallback (optional)

Don't run vision-language models on the Pi in the interactive path: a 3B model takes minutes
per image there. A Mac answers in seconds.

```bash
OLLAMA_HOST=0.0.0.0 ollama serve
```

```bash
ollama pull qwen2.5vl:7b
```

Then set `MEDPI_VLM_URL=http://<your-mac>.local:11434` on the Pi. It appears as **Ask the Mac**
in the "Select date area" dialog. The selected crop is sent only to your Mac, and the model
only transcribes text; MedPi parses it, and you confirm the result.

### Product register (optional, e.g. Singapore)

Download the *Listing of Registered Therapeutic Products* CSV from data.gov.sg (Singapore Open
Data Licence), then:

```bash
/opt/medpi/venv/bin/medpi import-products listing.csv --source HSA
```

Names on photos are then fuzzy-matched against registered product names. Columns are detected
automatically, so other listings (openFDA NDC, ARTG…) work too. These registers have no
barcodes; MedPi learns barcodes from your own confirmed scans instead.

### Reminders

- **Calendar:** Settings → Expiry calendar shows a QR code and a `webcal://` link. Subscribe once per phone.
- **Digest:** weekly by default, with a link to each pack. Configure ntfy (self-hostable), a Home Assistant webhook, Telegram, email, or Apprise. Use **Settings → Send a test** to check.
- **Home Assistant sensor:** poll `/api/v1/summary`:

```yaml
rest:
  - resource: http://medpi.local/api/v1/summary
    scan_interval: 3600
    sensor:
      - name: "Expired medicines"
        value_template: "{{ value_json.expired }}"
```

## Evaluating and improving the scanner

```bash
.venv/bin/medpi scan photo.jpg -v
```

This shows the suggestions, the expiry tier and choices, and all recognised text.

Label 50–100 of your own photos in a CSV (`image,expiry,name`), stratified across barcode
packs, local OTC boxes, strips, bottles and clinic labels. Freeze it as your test set:

```bash
.venv/bin/medpi eval labels.csv --images ./photos
```

It reports **top-1** and **top-3** accuracy at month precision, the **false-confident rate**
(wrong with score ≥ 0.85), how often no date was offered, name accuracy, and p50/p90 latency.
Suggested gates: top-1 ≥ 80% and top-3 ≥ 92% with false-confident ≤ 1%, then top-1 ≥ 90%.
If false-confident ever exceeds 1%, raise the threshold. Speed never beats correctness.

**Settings → OCR training data** exports photos, OCR boxes and your confirmed values as
`labels.jsonl`. Iterate on the parser in seconds without re-running OCR:

```bash
.venv/bin/medpi eval labels.jsonl --parser-only
```

The natural next step is a small date-region detector trained on the public ExpDate dataset
(CC BY 4.0) plus these corrections.

## Operations and security

- Logs: `journalctl -u medpi -f`. Health check: `/healthz`.
- Upgrade: `git pull && sudo deploy/install.sh` (keeps data and settings; the DB is snapshotted before migrations).
- Backups: a nightly DB backup lands in `/var/lib/medpi/backups`. Copy it off the Pi, for example with restic to your Mac or NAS (`restic -r sftp:mac:/backups/medpi backup /var/lib/medpi`). Test a restore now and then:

```bash
medpi restore /var/lib/medpi/backups/medpi-full-20261207-210000.zip
```

  Stop the server before restoring.
- Harden the Pi: `ufw allow from 192.168.0.0/16 to any port 80,443 proto tcp`, SSH keys only, `unattended-upgrades`.
- Set `MEDPI_ACCESS_CODE` if guests use your Wi-Fi.
- Treat photos as health data: keep backups encrypted (restic does this) and leave cloud channels off unless you need them.

**Deliberately not built:** dosing, interaction checks, "what is this for" summaries, substitution advice or "still OK after expiry" guidance. Suggested tags are plain household labels you choose to apply.

## Project layout

```
medpi/
  ocr/          dates.py (expiry rules), fields.py, barcodes.py (GS1, Digital Link, QR text),
                pipeline.py (cascade), redact.py, quality.py, vlm.py, engines.py, drugs.py
  services/     inventory (PAO, effective expiry), alerts, notify, calendar, reference,
                backup, insights, scanning, photos, prefs, demo
  web/          FastAPI app, pages, JSON API, templates, static (CSS/JS, no build step)
  migrations/   SQL schema migrations (tracked with PRAGMA user_version)
deploy/         install.sh, systemd unit, avahi service, Caddyfile, nginx example
tests/          pytest suite
```

Run the tests with `.venv/bin/python -m pytest`.

## Ideas for later

- A small date-region detector trained on ExpDate plus your corrections, run before OCR.
- Live in-browser barcode scanning (zxing-wasm) once HTTPS is set up.
- Per-person PIN accounts; soft-delete with a 30-day trash.
- Recall matching by lot number (openFDA; the HSA announcements page).
