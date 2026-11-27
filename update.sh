#!/bin/bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
if [ "$(id -u)" -ne 0 ]; then
  echo 'Bitte sudo bash update.sh ausführen.' >&2
  exit 1
fi
if [ "$#" -gt 1 ]; then
  echo 'Aufruf: sudo bash update.sh [/dev/input/by-id/...-event-kbd]' >&2
  exit 1
fi
if [ "$#" -eq 1 ]; then
  case "$1" in
    /dev/input/by-id/*-event-kbd|/dev/input/by-path/*-event-kbd|/dev/input/event[0-9]*) ;;
    *) echo 'Bitte den Linux-Eingabepfad des GM865 im USB-Tastaturmodus angeben.' >&2; exit 1 ;;
  esac
  if [ ! -c "$1" ]; then
    echo "Scanner-Gerät fehlt: $1" >&2
    exit 1
  fi
  python3 - "$1" <<'PYCONFIG'
import json
import os
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

path = Path('/etc/barcode-vorrat/config.json')
config = json.loads(path.read_text())
metadata = path.stat()
config.update(scanner=sys.argv[1], scanner_gpio_trigger=False, scanner_mode='usb')
with NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as temp:
    temporary_path = Path(temp.name)
    try:
        os.fchown(temp.fileno(), metadata.st_uid, metadata.st_gid)
        os.fchmod(temp.fileno(), metadata.st_mode & 0o777)
        json.dump(config, temp, indent=2)
        temp.write('\n')
        temp.flush()
        temporary_path.replace(path)
    finally:
        temporary_path.unlink(missing_ok=True)
PYCONFIG
fi
if ! /usr/bin/python3 -c 'import serial, paho.mqtt.client, lxml' 2>/dev/null; then
  apt-get update
  apt-get install -y python3-serial python3-paho-mqtt python3-lxml
fi
usermod -aG dialout barcode-vorrat
systemctl stop barcode-vorrat
install -m 644 app.py store.py images.py screens.py interfaces.py uart.py inventory_api.py /opt/barcode-vorrat/
rm -rf /opt/barcode-vorrat/vendor
cp -r vendor /opt/barcode-vorrat/vendor
install -m 644 barcode-vorrat.service /etc/systemd/system/barcode-vorrat.service
bash install-admin.sh
systemctl restart barcode-vorrat
systemctl --no-pager status barcode-vorrat

