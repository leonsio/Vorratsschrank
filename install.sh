#!/bin/bash
set -euo pipefail
if [ "$(id -u)" -ne 0 ]; then
  echo 'Bitte mit sudo bash install.sh starten.' >&2
  exit 1
fi
cd -- "$(dirname -- "$0")"
apt-get update
apt-get install -y python3-pil python3-numpy python3-spidev python3-smbus python3-gpiozero python3-rpi.gpio python3-evdev python3-serial python3-paho-mqtt python3-requests python3-bs4 python3-lxml fonts-dejavu-core
raspi-config nonint do_spi 0
raspi-config nonint do_i2c 0
id barcode-vorrat >/dev/null 2>&1 || useradd --system --user-group --home-dir /var/lib/barcode-vorrat --shell /usr/sbin/nologin barcode-vorrat
usermod -aG input,spi,i2c,gpio,dialout barcode-vorrat
install -d /opt/barcode-vorrat /var/lib/barcode-vorrat /etc/barcode-vorrat
cp app.py store.py images.py screens.py interfaces.py uart.py inventory_api.py /opt/barcode-vorrat/
cp -r vendor /opt/barcode-vorrat/
if [ ! -f /etc/barcode-vorrat/config.json ]; then
  install -m 640 -o root -g barcode-vorrat config.json /etc/barcode-vorrat/config.json
fi
chown -R barcode-vorrat:barcode-vorrat /var/lib/barcode-vorrat
install -m 644 barcode-vorrat.service /etc/systemd/system/
bash install-admin.sh
printf '\nUART-Port und Baudrate in /etc/barcode-vorrat/config.json bei Bedarf anpassen. Für USB scanner_mode auf usb setzen und den Eingabepfad eintragen.\n'
printf '\nDanach: sudo systemctl enable --now barcode-vorrat\nSPI/I2C benötigen ggf. einen Neustart. Bestehende Display-Demos vorher beenden.\n'

