#!/usr/bin/env bash
# Install (or upgrade) MedPi on Raspberry Pi OS / Debian / Ubuntu.
#
#   git clone <this repo> medpi && cd medpi
#   sudo deploy/install.sh --hostname medpi
#
# Then open http://medpi.local from any phone on the same Wi-Fi.
set -euo pipefail

APP_DIR=/opt/medpi
DATA_DIR=/var/lib/medpi
CONF_DIR=/etc/medpi
PORT=80
NEW_HOSTNAME=""
WITH_OCR=1
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

usage() {
  cat <<EOF
Usage: sudo $0 [--hostname NAME] [--port PORT] [--no-rapidocr]

  --hostname NAME   set the Pi's hostname so MedPi is reachable at http://NAME.local
  --port PORT       port to listen on (default 80)
  --no-rapidocr     skip the neural OCR engine and use Tesseract only (lighter, less accurate)
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --hostname) NEW_HOSTNAME="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --no-rapidocr) WITH_OCR=0; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
  esac
done

if [[ $EUID -ne 0 ]]; then
  echo "Please run with sudo." >&2
  exit 1
fi

ARCH="$(uname -m)"
if [[ "$ARCH" == armv7l || "$ARCH" == armv6l ]] && [[ $WITH_OCR -eq 1 ]]; then
  echo "32-bit OS detected ($ARCH): ONNX Runtime has no wheels here, using Tesseract only."
  echo "For the better OCR engine, use 64-bit Raspberry Pi OS."
  WITH_OCR=0
fi

echo "==> Installing system packages"
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip tesseract-ocr tesseract-ocr-eng avahi-daemon sqlite3 rsync >/dev/null

echo "==> Creating the medpi user and directories"
id medpi >/dev/null 2>&1 || useradd --system --home-dir "$DATA_DIR" --shell /usr/sbin/nologin medpi
mkdir -p "$APP_DIR" "$DATA_DIR" "$CONF_DIR"

echo "==> Copying the app to $APP_DIR/src"
rsync -a --delete --exclude .venv --exclude .git --exclude data --exclude '__pycache__' --exclude .claude \
  "$SRC_DIR/" "$APP_DIR/src/"

echo "==> Creating the Python environment (this takes a few minutes on a Pi)"
[[ -x "$APP_DIR/venv/bin/python" ]] || python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q --upgrade pip wheel
if [[ $WITH_OCR -eq 1 ]]; then
  "$APP_DIR/venv/bin/pip" install -q "$APP_DIR/src[ocr]"
  # The headless OpenCV build needs no GUI/X11 libraries (Pi OS Lite friendly).
  "$APP_DIR/venv/bin/pip" uninstall -q -y opencv-python >/dev/null 2>&1 || true
  "$APP_DIR/venv/bin/pip" install -q opencv-python-headless
else
  "$APP_DIR/venv/bin/pip" install -q "$APP_DIR/src"
fi
if ! "$APP_DIR/venv/bin/pip" install -q zxing-cpp; then
  echo "    (zxing-cpp unavailable on this platform: barcode/DataMatrix reading disabled)"
fi
# Optional extras: HEIC photos from iPhones, Apprise notifications, fast product-name matching.
for extra in pillow-heif apprise rapidfuzz; do
  "$APP_DIR/venv/bin/pip" install -q "$extra" || echo "    ($extra unavailable on this platform — skipped)"
done

echo "==> Configuration in $CONF_DIR/medpi.env"
if [[ ! -f "$CONF_DIR/medpi.env" ]]; then
  cp "$SRC_DIR/.env.example" "$CONF_DIR/medpi.env"
  sed -i "s|^MEDPI_DATA_DIR=.*|MEDPI_DATA_DIR=$DATA_DIR|; s|^MEDPI_PORT=.*|MEDPI_PORT=$PORT|" "$CONF_DIR/medpi.env"
  if [[ -n "$NEW_HOSTNAME" ]]; then
    sed -i "s|^MEDPI_BASE_URL=.*|MEDPI_BASE_URL=http://$NEW_HOSTNAME.local|" "$CONF_DIR/medpi.env"
  fi
fi
chown root:medpi "$CONF_DIR/medpi.env"
chmod 640 "$CONF_DIR/medpi.env"
chown -R medpi:medpi "$DATA_DIR"
chmod 750 "$DATA_DIR"

echo "==> Database"
runuser -u medpi -- env MEDPI_DATA_DIR="$DATA_DIR" "$APP_DIR/venv/bin/medpi" migrate

echo "==> systemd service"
install -m 644 "$SRC_DIR/deploy/medpi.service" /etc/systemd/system/medpi.service
systemctl daemon-reload
systemctl enable medpi >/dev/null
systemctl restart medpi

echo "==> mDNS (Bonjour) advertisement"
mkdir -p /etc/avahi/services
sed "s|<port>80</port>|<port>$PORT</port>|" "$SRC_DIR/deploy/avahi-medpi.service" > /etc/avahi/services/medpi.service
systemctl enable --now avahi-daemon >/dev/null 2>&1 || true

if [[ -n "$NEW_HOSTNAME" && "$(hostname)" != "$NEW_HOSTNAME" ]]; then
  echo "==> Setting hostname to $NEW_HOSTNAME"
  OLD_HOSTNAME="$(hostname)"
  hostnamectl set-hostname "$NEW_HOSTNAME"
  sed -i "s/\b$OLD_HOSTNAME\b/$NEW_HOSTNAME/g" /etc/hosts
  systemctl restart avahi-daemon || true
fi

sleep 2
URL="http://$(hostname).local$([[ "$PORT" == 80 ]] || echo ":$PORT")"
if systemctl is-active --quiet medpi; then
  echo
  echo "MedPi is running: $URL"
  echo "Settings: $CONF_DIR/medpi.env   Data: $DATA_DIR   Logs: journalctl -u medpi -f"
else
  echo "MedPi failed to start — check: journalctl -u medpi -n 50" >&2
  exit 1
fi
