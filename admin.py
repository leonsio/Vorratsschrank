"""Local web administration for the barcode inventory."""
import argparse
import base64
import csv
from contextlib import closing
from datetime import date
from email import policy
from email.parser import BytesParser
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import ipaddress
import json
import logging
from pathlib import Path
import re
import secrets
import sqlite3
import socket
import subprocess
import time
import zipfile
import shutil
from tempfile import TemporaryDirectory
from tempfile import NamedTemporaryFile
from urllib.parse import parse_qs, urlsplit

from PIL import Image

from images import product_image, save_jpeg, KWERY_LABELS, kwery_display, read_kwery_usage
from inventory_api import apply_inventory_action
from store import Store, valid_ean


PRODUCT = re.compile(r'/produkt/([0-9]{8,14})/([0-9]{1,19})(/loeschen|/bild)?')
IMAGE_LIMIT = 4_000_000
BACKUP_LIMIT = 32_000_000
BACKUP_IMAGE = re.compile(r'[0-9]{8,14}(?:\.manual)?\.jpg')
BACKUP_TABLES = ('categories', 'products', 'stock', 'settings')
DEFAULT_TRUSTED_NETWORKS = ('192.168.0.0/16',)
LOG_DEFAULT = 100
LOG_MAX = 500
LOG_UNITS = {
    'scanner': ('Scanner-Dienst', 'barcode-vorrat.service'),
    'web': ('Webverwaltung', 'barcode-admin.service'),
}


FIELDS = {
    'uart_port': ('UART-Gerät', '/dev/serial0', None),
    'uart_baudrate': ('Baudrate', 9600, (1200, 4000000)),
    'uart_gap_ms': ('UART-Paketpause · ms', 200, (0, 5000)),
    'lcd_rst': ('Display-Reset · BCM', 27, (0, 27)),
    'lcd_dc': ('Display-DC · BCM', 25, (0, 27)),
    'lcd_bl': ('Hintergrundbeleuchtung · BCM', 18, (0, 27)),
    'touch_rst': ('Touch-Reset · BCM', 17, (0, 27)),
    'touch_swap_xy': ('Touch-Achsen tauschen', False, None),
    'touch_flip_x': ('Touch-X spiegeln', False, None),
    'touch_flip_y': ('Touch-Y spiegeln', False, None),
    'touch_address': ('Touch-I²C-Adresse · dezimal', 56, (8, 119)),
    'spi_speed_hz': ('SPI-Takt · Hz', 32000000, (10000, 50000000)),
    'lcd_madctl': ('Display-Ausrichtung · MADCTL', 72, (0, 255)),
    'lcd_invert': ('Display-Farben invertieren', True, None),
    'http_debug': ('HTTP-Debug-Logs (JSON-Anfragen und Antworten)', False, None),
}

def load_config(path, settings=None):
    config = json.loads(path.read_text())
    if settings and settings.exists():
        overrides = json.loads(settings.read_text())
        config.update({name: overrides[name] for name in FIELDS if name in overrides})
    return config


def trusted_networks(config):
    """Missing config uses the LAN default; invalid config disables bypass."""
    values = config.get('web_trusted_networks', list(DEFAULT_TRUSTED_NETWORKS))
    try:
        if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
            raise ValueError('expected a list of CIDR strings')
        return tuple(ipaddress.ip_network(value, strict=True) for value in values)
    except ValueError:
        logging.warning('Ungültige web_trusted_networks: Anmeldung für alle Clients erforderlich.')
        return ()


def trusted_client(address, networks):
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip.version == network.version and ip in network for network in networks)


def trusted_host(header, local_address, aliases=()):
    """Do not bypass authentication for arbitrary DNS names (DNS rebinding)."""
    try:
        parsed = urlsplit('//' + header)
        if parsed.username is not None or parsed.password is not None or parsed.path or parsed.query or parsed.fragment:
            return False
        host = (parsed.hostname or '').rstrip('.').lower()
        if not host:
            return False
        try:
            return ipaddress.ip_address(host) == ipaddress.ip_address(local_address)
        except ValueError:
            hostname = socket.gethostname().rstrip('.').lower()
            return host in (hostname, hostname.split('.')[0] + '.local', *aliases)
    except ValueError:
        return False


STYLE = """
:root{color-scheme:light;font:16px system-ui;color:#152c27;background:#f0f4ef}
*{box-sizing:border-box}body{margin:0}header{background:#173b32;color:white}
nav,main{max-width:1050px;margin:auto;padding:22px 24px}
nav{display:flex;align-items:center;gap:22px;flex-wrap:wrap}
nav strong{margin-right:auto}nav a{color:#f1faf4}a{color:#1b654e}
h1{font-size:clamp(2rem,6vw,3.5rem);letter-spacing:-.055em;margin:12px 0}
h2{margin:0 0 16px;font-size:1.25rem}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(260px,100%),1fr));gap:16px}
section{overflow-x:auto;background:#fff;padding:22px;border:1px solid #d9e4db;border-radius:16px;margin:16px 0}
.grid section{margin:0}.metric{font-size:2rem;font-weight:700;display:block}
label{display:grid;gap:6px;font-weight:600}
input,select,button,.button{font:inherit;padding:10px 12px;border-radius:8px}
input,select{min-width:0;border:1px solid #9eafa4;background:#fff}
button,.button{border:1px solid #1b654e;background:#1b654e;color:#fff;cursor:pointer;text-decoration:none}
.actions{display:flex;gap:10px;flex-wrap:wrap;align-items:end}
.actions input{width:min(100%,16rem)}.notice{background:#dcefe4;padding:12px;border-radius:8px}
.error{background:#f9e4de}table{width:100%;border-collapse:collapse}
td,th{text-align:left;border-bottom:1px solid #e2e9e3;padding:10px 4px}
td:first-child{font-family:monospace}p{line-height:1.5}.muted{color:#48635a}
.photo{width:144px;height:144px;object-fit:contain;border-radius:12px;background:#f0f4ef}
.stock-photo{display:block;width:60px;height:60px;object-fit:contain;border-radius:8px;background:#f0f4ef}
.product-head{display:flex;gap:20px;align-items:center;flex-wrap:wrap}
.product-head h1{overflow-wrap:anywhere}.product-head p{margin:0}
.product-meta{display:grid;grid-template-columns:max-content 1fr;gap:8px 16px}
dd{margin:0;overflow-wrap:anywhere}dt{font-weight:600}
.editor{display:grid;gap:14px}.editor button{justify-self:start}
.lot{padding:14px 0;border-top:1px solid #d9e4db}
.lot h3{margin:0 0 8px;font-size:1rem}
.log-output{max-height:65vh;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;background:#152c27;color:#f1faf4;padding:16px;border-radius:8px;font:13px/1.5 monospace}
.danger{background:#962e25;border-color:#962e25}.danger-link{color:#962e25}
@media(max-width:520px){nav,main{padding:16px}section{padding:16px}.product-meta{grid-template-columns:1fr;gap:4px}dd{margin-bottom:10px}}
"""


def control(name, value):
    label, default, limits = FIELDS[name]
    if isinstance(default, bool):
        options = ''.join(f'<option value="{raw}"{" selected" if value is flag else ""}>{caption}</option>'
                          for raw, flag, caption in [('true', True, 'Ja'), ('false', False, 'Nein')])
        field = f'<select name="{name}">{options}</select>'
    else:
        constraints = f'type="number" min="{limits[0]}" max="{limits[1]}"' if limits else 'maxlength="200"'
        field = f'<input name="{name}" value="{escape(str(value))}" {constraints} required>'
    return f'<label>{label}{field}</label>'


def read_settings(form):
    settings = {}
    for name, (_, default, limits) in FIELDS.items():
        if name == 'http_debug' and name not in form:
            continue
        raw = form.get(name, [''])[0]
        if isinstance(default, bool) and raw in ('true', 'false'):
            settings[name] = raw == 'true'
        elif limits and re.fullmatch(r'[0-9]{1,8}', raw) and limits[0] <= int(raw) <= limits[1]:
            settings[name] = int(raw)
        elif name == 'uart_port' and re.fullmatch(r'/dev/(?:serial[0-9]+|tty[A-Za-z0-9]+|serial/by-id/[A-Za-z0-9_.:+-]+)', raw):
            settings[name] = raw
        else:
            raise ValueError(f'Ungültige Einstellung: {FIELDS[name][0]}')
    pins = [settings[key] for key in ('lcd_rst', 'lcd_dc', 'lcd_bl', 'touch_rst')]
    if len(set(pins)) != len(pins):
        raise ValueError('Jeder Reset-, DC- und BL-Pin braucht eine eigene BCM-Nummer.')
    return settings


def service_status():
    try:
        state = subprocess.run(
            ['/usr/bin/systemctl', 'is-active', 'barcode-vorrat.service'],
            capture_output=True, text=True, timeout=2, check=False,
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        state = ''
    return {'active': 'Aktiv', 'inactive': 'Inaktiv', 'failed': 'Fehler',
            'activating': 'Startet', 'deactivating': 'Wird beendet'}.get(state, 'Unbekannt')


def read_logs(source, count):
    units = [unit for _, unit in LOG_UNITS.values()] if source == 'all' else [LOG_UNITS[source][1]]
    command = ['/usr/bin/journalctl', '--no-pager', '--quiet', '--output=short-iso',
               '--reverse', '--lines', str(count)]
    for unit in units:
        command.extend(['--unit', unit])
    try:
        result = subprocess.run(command, capture_output=True, text=True,
                                encoding='utf-8', errors='replace', timeout=3, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return '', 'Dienstprotokoll konnte nicht gelesen werden.'
    if result.returncode != 0:
        return '', 'Dienstprotokoll nicht verfügbar. Journal-Berechtigungen prüfen.'
    return result.stdout.strip(), ''


class Admin(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def reply(self, code, body=b'', content_type='text/html; charset=utf-8', headers=()):
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        # Trust the socket peer only, never proxy-supplied addresses.
        forwarded = any(name in self.headers for name in
                        ('Forwarded', 'X-Forwarded-For', 'X-Real-IP', 'X-Forwarded-Host'))
        if (not forwarded
                and trusted_client(self.client_address[0], self.server.trusted_networks)
                and trusted_host(self.headers.get('Host', ''), self.connection.getsockname()[0],
                                 self.server.trusted_hosts)):
            return True
        supplied = self.headers.get('Authorization', '').encode()
        if secrets.compare_digest(supplied, self.server.authorization):
            return True
        self.reply(401, b'Anmeldung erforderlich.', 'text/plain; charset=utf-8',
                   [('WWW-Authenticate', 'Basic realm="Barcode-Vorrat"')])
        return False

    def page(self, title, content, status=200):
        title = escape(title)
        self.reply(status, f"""<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · Barcode-Vorrat</title><link rel="stylesheet" href="/style.css"></head>
<body><header><nav><strong>Barcode-Vorrat</strong><a href="/">Bestand</a>
<a href="/geraet">Gerät</a><a href="/backup">Datensicherung</a><a href="/logs">Logs</a></nav></header><main><h1>{title}</h1>{content}</main></body></html>""".encode())

    def stock(self, query, notice='', error=False):
        store = self.server.store
        items = store.inventory()
        visible = [item for item in items if any(query.casefold() in item[key].casefold()
                                                for key in ('ean', 'name', 'category'))]
        rows = []
        for item in visible:
            ean = escape(item['ean'])
            name = escape(item['name'])
            url = f'/produkt/{ean}/{item["category_id"]}'
            thumbnail = ean
            if product_image(self.server.image_root, item['ean']).is_file():
                thumbnail = (f'<a href="{url}" title="EAN: {ean}">'
                             f'<img class="stock-photo" src="{url}/bild" '
                             f'alt="{name} · EAN: {ean}" width="60" height="60" loading="lazy"></a>')
            rows.append(f'<tr><td>{thumbnail}</td><td><a href="{url}">{name}</a></td>'
                        f'<td>{escape(item["category"])}</td><td>{item["quantity"]}</td></tr>')
        rows = ''.join(rows)
        rows = rows or '<tr><td colspan="4">Keine passenden Artikel.</td></tr>'
        default_category = store.default_category()
        categories = ''.join(
            f'<option value="{category["id"]}"{" selected" if category["id"] == default_category else ""}>'
            f'{escape(category["name"])}</option>' for category in store.categories()
        )
        message = self.notice(notice, error)
        self.page('Bestand', f"""{message}
<div class="grid"><section><span class="metric">{len({item['ean'] for item in items})}</span>Artikelcodes</section>
<section><span class="metric">{sum(item['quantity'] for item in items)}</span>Stück gesamt</section>
<section><span class="metric">{service_status()}</span>Scanner-Dienst</section></div>
<section><h2>Manuell buchen</h2><form class="actions" method="post" action="/buchen">
{self.csrf}<label>EAN / UPC / GTIN<input name="ean" inputmode="numeric" maxlength="14" required></label>
<label>Kategorie<select name="category">{categories}</select></label>
<label>MHD <input type="date" name="best_before"></label>
<button name="mode" value="in">Einbuchen</button><button name="mode" value="out">Ausbuchen</button></form></section>
<section><h2>Artikel im Vorrat</h2><form class="actions" method="get" action="/">
<label>Barcode, Produkt oder Kategorie suchen<input name="q" value="{escape(query)}" maxlength="120"></label>
<button>Suchen</button><a class="button" href="/bestand.csv">CSV exportieren</a></form>
<form class="actions" method="post" action="/indizierung">{self.csrf}
<button>Alle Produkte neu indizieren</button>
<span class="muted">{store.lookup_queue_count()} Suchaufträge offen</span></form>
<table><thead><tr><th scope="col">Bild / EAN</th><th scope="col">Produkt</th><th scope="col">Kategorie</th><th scope="col">Stück</th></tr></thead>
<tbody>{rows}</tbody></table></section>""", 400 if error else 200)

    @property
    def csrf(self):
        return f'<input type="hidden" name="csrf" value="{self.server.csrf}">'

    @staticmethod
    def notice(message, error):
        if not message:
            return ''
        css = 'notice error' if error else 'notice'
        return f'<p class="{css}" role="status">{escape(message)}</p>'

    def kwery_status(self, config):
        kw = config.get('kwery') or {}
        if not isinstance(kw, dict):
            kw = {}
        usage = read_kwery_usage(self.server.image_root.parent / 'lookup-rate.sqlite3')
        limit = kw.get('credit_limit', 900)
        if type(limit) is not int or limit < 0:
            limit = 900
        def stamp(value):
            return time.strftime('%d.%m.%Y %H:%M:%S', time.localtime(value)) if value is not None else 'Noch nicht'
        def number(value):
            return f'{value:.2f}'.rstrip('0').rstrip('.') if value is not None else 'Unbekannt'
        rows = [
            ('Status', 'Aktiviert' if kw.get('enabled') else 'Deaktiviert'),
            ('Produktsuchaufträge (bisheriger Zähler)', str(usage['jobs'])),
            ('Daten-API-Aufrufe inkl. Jobstatus (seit Zähler-Update)', str(usage['data_calls'])),
            ('Lokal reservierte Credits / Limit', number(usage['reserved']) + ' / ' + str(limit)),
            ('Verbleibendes lokales Budget', number(max(0, limit - usage['reserved']))),
            ('Tatsächliches Kwery-Guthaben (letzter Abruf)', number(usage['balance'])),
            ('Tatsächlich verbrauchte Credits (Kwery)', number(usage['used'])),
            ('Guthabenabfragen (Anzahl)', str(usage['balance_calls'])),
            ('Guthaben-Datenstand', stamp(usage['balance_at'])),
            ('Letzter Abrufversuch', stamp(usage['last_attempt'])),
            ('Abrufstatus', 'Zähler nicht lesbar' if usage.get('unavailable') else
             (usage['status'] or 'Noch nicht abgefragt') if kw.get('dashboard_session_jwt') else
             'Kein Dashboard-Token konfiguriert'),
        ]
        info = ''.join(f'<dt>{escape(label)}</dt><dd>{escape(value)}</dd>' for label, value in rows)
        return ('<section><h2>Kwery API</h2><dl class="product-meta">' + info + '</dl>'
                '<p class="muted">Lokales Budget ist eine konservative Schätzung. '
                'Kontodaten gelten zum angezeigten Datenstand. '
                'Guthabenabfragen lösen keine Produktsuche aus.</p>'
                '<p><a href="/geraet">Anzeige aktualisieren</a></p></section>')

    def device(self, notice='', error=False):
        config = load_config(self.server.config_path, self.server.settings)
        fields = ''.join(control(name, config.get(name, default))
                         for name, (_, default, _) in FIELDS.items())
        self.page('Gerät', f"""{self.notice(notice, error)}
<section><h2>Scanner-Dienst · {service_status()}</h2>
<form method="post" action="/neustart">{self.csrf}<button>Dienst neu starten</button></form></section>
{self.kwery_status(config)}
<section><h2>Scanner, Display, Touch und Diagnose</h2>
<p class="muted">Beim Speichern startet der Scanner-Dienst neu. Der Pi bleibt eingeschaltet.</p>
<form method="post" action="/einstellungen">{self.csrf}<div class="grid">{fields}</div>
<p><button>Einstellungen speichern</button></p></form></section>""", 400 if error else 200)

    def logs(self, query):
        raw_count = query.get('count', [str(LOG_DEFAULT)])[0]
        try:
            count = max(1, min(LOG_MAX, int(raw_count)))
        except ValueError:
            count = LOG_DEFAULT
        source = query.get('source', ['all'])[0]
        if source not in ('all', *LOG_UNITS):
            source = 'all'
        options = ''.join(
            f'<option value="{key}"{" selected" if source == key else ""}>{escape(label)}</option>'
            for key, label in [('all', 'Alle Dienste')] +
                              [(key, label) for key, (label, _) in LOG_UNITS.items()]
        )
        output, error = read_logs(source, count)
        message = self.notice(error, True)
        if not output and not error:
            message = self.notice('Keine Logeinträge vorhanden.', False)
        self.page('Logs', f"""<section><form class="actions" method="get" action="/logs">
<label>Dienst<select name="source">{options}</select></label>
<label>Anzahl Einträge<input type="number" name="count" min="1" max="{LOG_MAX}" value="{count}" required></label>
<button>Aktualisieren</button></form>
<p class="muted">Neueste Einträge zuerst · maximal {LOG_MAX} Einträge</p>
{message}<pre class="log-output">{escape(output)}</pre></section>""", 503 if error else 200)

    def product_form(self, action, fields, *, multipart=False):
        enctype = ' enctype="multipart/form-data"' if multipart else ''
        return (f'<form class="actions" method="post" action="{self.product_url}"{enctype}>'
                f'{self.csrf}<input type="hidden" name="action" value="{action}">{fields}</form>')

    def find_product(self, ean, category):
        store = self.server.store
        lots = store.lots(ean, category)
        if not lots:
            self.page('Bestandseintrag nicht gefunden', '<a href="/">Zum Bestand</a>', 404)
            return None
        return store.product(ean), lots

    def detail(self, ean, category, notice='', error=False, confirm=False):
        entry = self.find_product(ean, category)
        if entry is None:
            return
        item, lots = entry
        self.product_url = f'/produkt/{ean}/{category}'
        store = self.server.store
        categories = store.categories()
        label = escape(next((c['name'] for c in categories if c['id'] == category), ''))
        name = escape(item['name'])
        if confirm:
            button = self.product_form('delete', '<button class="danger">Bestand endgültig löschen</button>')
            self.page('Bestand löschen', f'<section><p>„{name}“ vollständig aus „{label}“ entfernen?</p>'
                      f'{button}<p><a href="{self.product_url}">Abbrechen</a></p></section>')
            return
        image = product_image(self.server.image_root, ean)
        photo = (f'<img class="photo" src="{self.product_url}/bild" alt="Produktbild">'
                 if image.is_file() else '')
        if image.name.endswith('.manual.jpg') and image.is_file():
            item.update(image_source='Manuell', image_source_url='', image_url='')
        elif image.is_file() and not item.get('image_source'):
            item['image_source'] = 'Unbekannt (Altbestand)'
        info = ''.join(f'<dt>{label}</dt><dd>{escape(str(item[key]))}</dd>' for key, label in (
            ('brand', 'Marke'), ('package_size', 'Packung'), ('nutriscore', 'Nutri-Score'),
            ('product_categories', 'Produktgruppen'), ('ingredients', 'Zutaten'),
            ('name_source', 'Namensquelle'), ('source_url', 'Produktseite'),
            ('food_source', 'Lebensmitteldaten'), ('image_source', 'Bildquelle'),
            ('image_source_url', 'Bild-Produktseite'), ('image_url', 'Bild-URL'),
        ) if item.get(key))
        info += ''.join(f'<dt>{label}</dt><dd>{escape(kwery_display(item[key]))}</dd>'
                        for key, label in KWERY_LABELS if key in item and item[key] is not None)
        target_options = ''.join(f'<option value="{c["id"]}">{escape(c["name"])}</option>'
                                 for c in categories if c['id'] != category)
        move = self.product_form('move', f'<label>Zielkategorie<select name="target" required>{target_options}'
                                 '</select></label><button>Verschieben</button>') if target_options else ''
        lot_forms = ''.join(self.lot_editor(lot) for lot in lots)
        adjust = self.product_form('in', '<button>+1 Stück</button>') + self.product_form('out', '<button>−1 Stück</button>')
        rename = self.product_form('rename', f'<label>Eigener Name<input name="name" maxlength="120" '
                                   f'value="{escape(store.custom_name(ean) or "")}" placeholder="{name}"></label>'
                                   '<button>Name speichern</button>')
        shelf = self.product_form('shelf', '<label>Typische Haltbarkeit in Tagen<input name="days" type="number" '
                                  f'min="1" max="36500" value="{escape(str(item.get("shelf_life_days") or ""))}"></label>'
                                  '<button>Haltbarkeit speichern</button>')
        upload = self.product_form('image', '<label>Bilddatei<input type="file" name="photo" '
                                   'accept="image/jpeg,image/png,image/webp" required></label><button>Bild hochladen</button>',
                                   multipart=True)
        lookup_status = store.lookup_state(ean)
        lookup_pending = store.lookup_queued(ean)
        refresh = self.product_form('refresh', '<button>Produktdaten aktualisieren</button>')
        self.page(item['name'], f"""{self.notice(notice, error)}
<p><a href="/">← Zum Bestand</a></p>
<section class="product-head">{photo}<div><h2>{label}</h2><p>Barcode {ean} · {sum(lot['quantity'] for lot in lots)} Stück</p></div></section>
<div class="grid">
<section><h2>Bestand &amp; MHD</h2><div class="actions">{adjust}</div>{lot_forms}
<div class="editor">{move}<a class="danger-link" href="{self.product_url}/loeschen">Bestand löschen</a></div></section>
<section><h2>Produktdaten</h2><dl class="product-meta">{info}</dl><div class="editor">{rename}{shelf}{refresh}</div>
<p class="muted" role="status">{escape(lookup_status)}</p>
{f'<a href="{self.product_url}">Status aktualisieren</a>' if lookup_pending else ''}</section>
</div>
<section><h2>Produktbild</h2><p class="muted">JPEG, PNG oder WebP bis 4 MB. Eigene Bilder bleiben bei der Online-Suche erhalten.</p>{upload}</section>
""", 400 if error else 200)

    def lot_editor(self, lot):
        amount = lot['quantity']
        best_before = lot['best_before']
        value = escape(best_before or '')
        label = date.fromisoformat(best_before).strftime('%d.%m.%Y') if best_before else 'Ohne MHD'
        hidden = f'<input type="hidden" name="old" value="{value}">'
        quantity = self.product_form('quantity', hidden + f'<input type="hidden" name="current" value="{amount}">'
                                     f'<label>Menge<input type="number" name="quantity" min="0" max="999999" '
                                     f'value="{amount}" required></label><button>Menge speichern</button>')
        expiry = self.product_form('date', hidden + f'<label>Neues MHD für ein Stück<input type="date" '
                                   f'name="best_before" value="{value}"></label><button>MHD speichern</button>')
        return f'<div class="lot editor"><h3>{label} · {amount} Stück</h3>{quantity}{expiry}</div>'

    def backup_page(self, notice='', error=False):
        self.page('Datensicherung', f"""{self.notice(notice, error)}
<section><h2>Backup herunterladen</h2><p>Bestand, Produktdaten, Kategorien, MHD und Bilder als ZIP-Datei sichern.</p>
<a class="button" href="/backup.zip">Backup herunterladen</a></section>
<section><h2>Backup wiederherstellen</h2><p>Der aktuelle Bestand und alle Produktbilder werden ersetzt.
Währenddessen bitte nicht scannen oder über Home Assistant buchen.</p>
<form class="editor" method="post" action="/backup" enctype="multipart/form-data">
{self.csrf}<input type="hidden" name="action" value="restore">
<label>ZIP-Datei (max. 32 MB)<input type="file" name="photo" accept=".zip" required></label>
<label><span><input type="checkbox" name="confirm" value="yes" required> Aktuelle Daten ersetzen</span></label>
<button class="danger">Backup wiederherstellen</button></form></section>""", 400 if error else 200)

    def download_backup(self):
        try:
            with TemporaryDirectory() as temp:
                path = Path(temp) / 'inventory.sqlite3'
                with closing(sqlite3.connect(path)) as target:
                    self.server.store.db.backup(target)
                output = io.BytesIO()
                with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
                    archive.write(path, 'inventory.sqlite3')
                    for image in sorted(self.server.image_root.iterdir()):
                        if BACKUP_IMAGE.fullmatch(image.name) and image.is_file() and not image.is_symlink():
                            archive.write(image, 'images/' + image.name)
                        if output.tell() > BACKUP_LIMIT:
                            raise ValueError('Backup überschreitet 32 MB.')
                if output.tell() > BACKUP_LIMIT:
                    raise ValueError('Backup überschreitet 32 MB.')
                self.reply(200, output.getvalue(), 'application/zip',
                           [('Content-Disposition', f'attachment; filename="vorrat-{date.today()}.zip"')])
        except (OSError, sqlite3.Error, ValueError):
            logging.exception('Backup fehlgeschlagen')
            self.backup_page('Backup fehlgeschlagen oder größer als 32 MB.', True)

    def restore_backup(self, form, upload):
        if form.get('confirm') != ['yes'] or not upload:
            self.backup_page('Bitte Wiederherstellung bestätigen.', True)
            return
        if self.server.store.lookup_running():
            self.backup_page('Bitte laufende Produktsuche abschließen lassen.', True)
            return
        db = self.server.store.db
        root = self.server.image_root
        try:
            with TemporaryDirectory(dir=root.parent) as temp:
                stage = Path(temp)
                incoming = stage / 'images'
                incoming.mkdir()
                old = stage / 'old'
                old.mkdir()
                with zipfile.ZipFile(io.BytesIO(upload)) as archive:
                    entries = archive.infolist()
                    names = [entry.filename for entry in entries]
                    if (len(names) != len(set(names)) or 'inventory.sqlite3' not in names
                            or sum(e.file_size for e in entries) > 128_000_000 or len(entries) > 10000):
                        raise ValueError('Ungültiges oder zu großes Backup.')
                    for entry in entries:
                        name = entry.filename
                        if name == 'inventory.sqlite3':
                            target = stage / name
                        elif name.startswith('images/') and BACKUP_IMAGE.fullmatch(name[7:]):
                            target = incoming / name[7:]
                        else:
                            raise ValueError('Unbekannter Archiveintrag.')
                        with archive.open(entry) as source, target.open('wb') as dest:
                            shutil.copyfileobj(source, dest)
                        if target.parent == incoming:
                            with Image.open(target) as image:
                                if image.format != 'JPEG':
                                    raise ValueError('Ungültiges Produktbild.')
                                image.verify()
                with closing(sqlite3.connect((stage / 'inventory.sqlite3').as_uri() + '?mode=ro', uri=True)) as source:
                    source.execute('PRAGMA trusted_schema=OFF')
                    if source.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                        raise ValueError('Beschädigte Datenbank.')
                    for table in BACKUP_TABLES:
                        if source.execute("SELECT type FROM sqlite_master WHERE name=?", (table,)).fetchone() != ('table',):
                            raise ValueError('Inkompatible Datenbank.')
                    columns = {'categories': 'id,name,normalized', 'products': 'ean,metadata,custom_name,shelf_life_days',
                               'stock': 'ean,category_id,best_before,quantity', 'settings': 'key,value'}
                    if not source.execute('SELECT 1 FROM categories WHERE id=1').fetchone():
                        raise ValueError('Standardkategorie fehlt.')
                    for ean, metadata in source.execute('SELECT ean,metadata FROM products'):
                        if not valid_ean(ean) or not isinstance(json.loads(metadata), dict):
                            raise ValueError('Ungültige Produktdaten.')
                    for existing in root.iterdir():
                        if BACKUP_IMAGE.fullmatch(existing.name) and existing.is_file():
                            shutil.copy2(existing, old / existing.name)
                    changed = []
                    try:
                        with db:
                            db.execute('BEGIN IMMEDIATE')
                            if db.execute('SELECT 1 FROM lookup_queue WHERE running=1 LIMIT 1').fetchone():
                                raise ValueError('Produktsuche läuft.')
                            db.execute('DELETE FROM lookup_queue')
                            db.execute('DELETE FROM lookup_history')
                            for table in reversed(BACKUP_TABLES):
                                db.execute('DELETE FROM ' + table)
                            for table in BACKUP_TABLES:
                                cols = columns[table]
                                db.executemany(f'INSERT INTO {table} ({cols}) VALUES ({",".join("?" for _ in cols.split(","))})',
                                               source.execute(f'SELECT {cols} FROM {table}'))
                            db.execute("INSERT OR REPLACE INTO settings VALUES ('web_image_revision', ?)", (time.time_ns(),))
                            for name in set(p.name for p in old.iterdir()) | set(p.name for p in incoming.iterdir()):
                                changed.append(name)
                                if (incoming / name).exists():
                                    (incoming / name).replace(root / name)
                                else:
                                    (root / name).unlink(missing_ok=True)
                    except Exception:
                        for name in changed:
                            if (old / name).exists():
                                (old / name).replace(root / name)
                            else:
                                (root / name).unlink(missing_ok=True)
                        raise
                self.server.store.revision += 1
            self.backup_page('Backup wiederhergestellt.')
        except (OSError, ValueError, TypeError, sqlite3.Error, zipfile.BadZipFile, RuntimeError, Image.DecompressionBombError):
            logging.exception('Wiederherstellung fehlgeschlagen')
            self.backup_page('Wiederherstellung fehlgeschlagen. Bitte Backup prüfen.', True)

    def do_GET(self):
        if not self.authorized():
            return
        url = urlsplit(self.path)
        if url.path == '/':
            query = parse_qs(url.query)
            notice = 'Buchung gespeichert.' if 'gebucht' in query else ''
            if re.fullmatch(r'[0-9]{1,9}', query.get('indiziert', [''])[0]):
                notice = query['indiziert'][0] + ' Produkte zur Indizierung vorgemerkt.'
            self.stock(query.get('q', [''])[0][:120], notice)
        elif match := PRODUCT.fullmatch(url.path):
            ean, category, view = match.groups()
            if not valid_ean(ean) or int(category) > 2**63 - 1:
                self.page('Bestandseintrag nicht gefunden', '', 404)
            elif view == '/bild':
                try:
                    data = product_image(self.server.image_root, ean).read_bytes()
                except FileNotFoundError:
                    self.page('Bild nicht gefunden', '', 404)
                else:
                    self.reply(200, data, 'image/jpeg')
            else:
                self.detail(ean, int(category), 'Änderung gespeichert.' if url.query == 'gespeichert=1' else '',
                            confirm=view == '/loeschen')
        elif url.path == '/backup':
            self.backup_page()
        elif url.path == '/backup.zip':
            self.download_backup()
        elif url.path == '/geraet':
            sent = 'Änderung gespeichert. Der Dienstneustart wurde angefordert.' if url.query == 'gesendet=1' else ''
            self.device(sent)
        elif url.path == '/logs':
            self.logs(parse_qs(url.query))
        elif url.path == '/style.css':
            self.reply(200, STYLE.encode(), 'text/css; charset=utf-8')
        elif url.path == '/bestand.csv':
            output = io.StringIO()
            writer = csv.writer(output, delimiter=';')
            writer.writerow(('Barcode', 'Stück'))
            writer.writerows(self.server.store.items())
            self.reply(200, output.getvalue().encode('utf-8-sig'), 'text/csv; charset=utf-8',
                       [('Content-Disposition', 'attachment; filename="bestand.csv"')])
        else:
            self.page('Seite nicht gefunden', '', 404)

    def do_POST(self):
        if not self.authorized():
            return
        upload = None
        try:
            content_type = self.headers.get_content_type()
            length = self.headers.get('Content-Length', '')
            if not re.fullmatch(r'[0-9]{1,8}', length):
                raise ValueError()
            size = int(length)
            if content_type == 'application/x-www-form-urlencoded' and size <= 8192:
                form = parse_qs(self.rfile.read(size).decode(), max_num_fields=32)
            elif content_type == 'multipart/form-data' and self.path == '/backup' and size <= BACKUP_LIMIT + 8192:
                form, upload = self.read_upload(size, backup=True)
            elif (content_type == 'multipart/form-data' and size <= IMAGE_LIMIT + 8192
                  and PRODUCT.fullmatch(self.path)):
                form, upload = self.read_upload(size)
            else:
                raise ValueError()
        except (OSError, ValueError):
            self.page('Ungültige Anfrage', '<p>Bilddateien dürfen bis zu 4 MB, Backups bis zu 32 MB groß sein.</p>', 400)
            return
        if not secrets.compare_digest(form.get('csrf', [''])[0].encode(), self.server.csrf.encode()):
            self.page('Anfrage abgelehnt', '<p>Bitte die Seite neu laden.</p>', 403)
            return
        if self.path == '/backup':
            self.restore_backup(form, upload)
        elif self.path == '/buchen':
            self.book(form)
        elif self.path == '/indizierung':
            count = self.server.store.request_all_lookups()
            self.reply(303, headers=[('Location', f'/?indiziert={count}')])
        elif match := PRODUCT.fullmatch(self.path):
            ean, category, extra = match.groups()
            if extra or not valid_ean(ean) or int(category) > 2**63 - 1:
                self.page('Bestandseintrag nicht gefunden', '', 404)
            else:
                self.edit_product(ean, int(category), form, upload)
        elif self.path in ('/einstellungen', '/neustart'):
            self.apply_settings(form)
        else:
            self.page('Seite nicht gefunden', '', 404)

    def read_upload(self, size, backup=False):
        boundary = self.headers.get_boundary()
        if not boundary or not re.fullmatch(r"[A-Za-z0-9'()+_,./:=?-]{1,70}", boundary):
            raise ValueError()
        message = BytesParser(policy=policy.default).parsebytes(
            f'Content-Type: multipart/form-data; boundary="{boundary}"\r\n\r\n'.encode() + self.rfile.read(size))
        parts = list(message.iter_parts())
        if message.defects or len(parts) != (4 if backup else 3):
            raise ValueError()
        form, photo = {}, None
        for part in parts:
            name = part.get_param('name', header='content-disposition')
            data = part.get_payload(decode=True)
            if name in (('csrf', 'action', 'confirm') if backup else ('csrf', 'action')) and name not in form and isinstance(data, bytes) and len(data) <= 128:
                form[name] = [data.decode()]
            elif name == 'photo' and photo is None and isinstance(data, bytes) and 0 < len(data) <= (BACKUP_LIMIT if backup else IMAGE_LIMIT):
                photo = data
            else:
                raise ValueError()
        return form, photo

    def edit_product(self, ean, category, form, upload):
        store = self.server.store
        if self.find_product(ean, category) is None:
            return

        def field(key):
            return form.get(key, [''])[0]

        action = field('action')
        target = category
        try:
            if action == 'quantity':
                old = date.fromisoformat(field('old')).isoformat() if field('old') else None
                store.set_lot_quantity(ean, category, old, int(field('current')), int(field('quantity')))
            elif action == 'shelf':
                store.edit_product(ean, 'shelf_life_days', int(field('days')) if field('days') else None)
            elif action == 'image':
                if not upload:
                    raise ValueError('Bitte eine Bilddatei auswählen.')
                try:
                    save_jpeg(upload, self.server.image_root / (ean + '.manual.jpg'), ['JPEG', 'PNG', 'WEBP'])
                except (OSError, Image.DecompressionBombError) as exc:
                    raise ValueError('Bitte ein gültiges JPEG-, PNG- oder WebP-Bild auswählen.') from exc
                store.save_metadata(ean, {'image_source': 'Manuell', 'image_source_url': '', 'image_url': ''})
                store.save_setting('web_image_revision', time.time_ns())
            elif action == 'refresh':
                self.start_lookup(ean)
            elif action in ('in', 'out', 'delete', 'rename', 'date', 'move'):
                payload = dict(action=action, code=ean, category_id=category, name=field('name'),
                               old=field('old') or None, best_before=field('best_before') or None)
                if action == 'move':
                    target = int(field('target'))
                    payload['target_category_id'] = target
                apply_inventory_action(store, self.defer_lookup, payload)
            else:
                raise ValueError('Unbekannte Aktion.')
        except (ValueError, OverflowError) as exc:
            self.detail(ean, category, str(exc), True)
            return
        except sqlite3.Error:
            self.detail(ean, category, 'Änderung konnte nicht gespeichert werden. Bitte erneut versuchen.', True)
            return
        location = f'/produkt/{ean}/{target}?gespeichert=1' if store.lots(ean, target) else '/'
        self.reply(303, headers=[('Location', location)])

    def start_lookup(self, ean):
        self.server.store.request_lookup(ean, 3)

    def defer_lookup(self, ean, *, manual=False):
        return self.server.store.request_lookup(ean, 3) if manual else False

    def book(self, form):
        try:
            code = form.get('ean', [''])[0].strip()
            if not re.fullmatch(r'[0-9]{8,14}', code):
                raise ValueError('Bitte einen Barcode mit gültiger Prüfziffer eingeben.')
            payload = {
                'code': code,
                'action': form.get('mode', [''])[0],
                'category_id': int(form.get('category', ['0'])[0]),
                'best_before': form.get('best_before', [None])[0],
            }
            if payload['action'] not in ('in', 'out'):
                raise ValueError('Ungültige Buchungsaktion.')
            result = apply_inventory_action(self.server.store, self.defer_lookup, payload)
        except ValueError as exc:
            self.stock('', str(exc), True)
            return
        except sqlite3.Error:
            self.stock('', 'Die Buchung konnte nicht gespeichert werden. Bitte erneut versuchen.', True)
            return
        self.reply(303, headers=[('Location', '/?gebucht=1&q=' + result['ean'])])

    def apply_settings(self, form):
        path = self.server.settings
        try:
            if self.path == '/einstellungen':
                settings = read_settings(form)
            else:
                settings = json.loads(path.read_text()) if path.exists() else {}
            with NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as temp:
                temporary = Path(temp.name)
                try:
                    json.dump(settings, temp, indent=2)
                    temp.flush()
                    temporary.replace(path)
                finally:
                    temporary.unlink(missing_ok=True)
        except (OSError, ValueError) as exc:
            self.device(str(exc), True)
            return
        self.reply(303, headers=[('Location', '/geraet?gesendet=1')])


def main():
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--settings', type=Path, required=True)
    parser.add_argument('--password-file', type=Path, required=True)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8080)
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    networks = trusted_networks(config)
    aliases = config.get('web_trusted_hosts', [])
    if not isinstance(aliases, list) or not all(isinstance(value, str) for value in aliases):
        logging.warning('Ungültige web_trusted_hosts: keine zusätzlichen Hostnamen erlaubt.')
        aliases = []
    aliases = tuple(value.rstrip('.').lower() for value in aliases if value)
    password = args.password_file.read_text().strip()
    if len(password) < 16:
        parser.error('Das Admin-Passwort muss mindestens 16 Zeichen haben.')
    data = Path(config.get('data_dir', '/var/lib/barcode-vorrat'))
    data.mkdir(parents=True, exist_ok=True)
    with HTTPServer((args.host, args.port), Admin) as server:
        server.image_root = data / 'images'
        server.image_root.mkdir(exist_ok=True)
        server.db_path = data / 'inventory.sqlite3'
        server.config_path = args.config
        server.settings = args.settings
        server.csrf = secrets.token_urlsafe()
        server.trusted_networks = networks
        server.trusted_hosts = aliases
        server.authorization = b'Basic ' + base64.b64encode(f'admin:{password}'.encode())
        server.store = Store(server.db_path)
        try:
            server.serve_forever()
        finally:
            server.store.db.close()


if __name__ == '__main__':
    main()
