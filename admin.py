"""Local web administration for the barcode inventory."""
import argparse
import base64
import csv
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
from tempfile import NamedTemporaryFile
from urllib.parse import parse_qs, urlsplit

from inventory_api import apply_inventory_action
from store import Store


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
}

def load_config(path, settings=None):
    config = json.loads(path.read_text())
    if settings and settings.exists():
        overrides = json.loads(settings.read_text())
        config.update({name: overrides[name] for name in FIELDS if name in overrides})
    return config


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
        self.send_header('Content-Security-Policy', "default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        supplied = self.headers.get('Authorization', '').encode()
        if secrets.compare_digest(supplied, self.server.authorization):
            return True
        self.reply(401, b'Anmeldung erforderlich.', 'text/plain; charset=utf-8',
                   [('WWW-Authenticate', 'Basic realm="Barcode-Vorrat"')])
        return False

    def page(self, title, content, status=200):
        self.reply(status, f"""<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · Barcode-Vorrat</title><link rel="stylesheet" href="/style.css"></head>
<body><header><nav><strong>Barcode-Vorrat</strong><a href="/">Bestand</a>
<a href="/geraet">Gerät</a></nav></header><main><h1>{title}</h1>{content}</main></body></html>""".encode())

    def stock(self, query, notice='', error=False):
        store = self.server.store
        items = store.inventory()
        visible = [item for item in items if any(query.casefold() in item[key].casefold()
                                                for key in ('ean', 'name', 'category'))]
        rows = ''.join(
            f'<tr><td>{escape(item["ean"])}</td><td>{escape(item["name"])}</td>'
            f'<td>{escape(item["category"])}</td><td>{item["quantity"]}</td></tr>'
            for item in visible
        )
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
<table><thead><tr><th scope="col">Barcode</th><th scope="col">Produkt</th><th scope="col">Kategorie</th><th scope="col">Stück</th></tr></thead>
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

    def device(self, notice='', error=False):
        config = load_config(self.server.config_path, self.server.settings)
        fields = ''.join(control(name, config.get(name, default))
                         for name, (_, default, _) in FIELDS.items())
        self.page('Gerät', f"""{self.notice(notice, error)}
<section><h2>Scanner-Dienst · {service_status()}</h2>
<form method="post" action="/neustart">{self.csrf}<button>Dienst neu starten</button></form></section>
<section><h2>Scanner, Display und Touch</h2>
<p class="muted">Beim Speichern startet der Scanner-Dienst neu. Der Pi bleibt eingeschaltet.</p>
<form method="post" action="/einstellungen">{self.csrf}<div class="grid">{fields}</div>
<p><button>Einstellungen speichern</button></p></form></section>""", 400 if error else 200)

    def do_GET(self):
        if not self.authorized():
            return
        url = urlsplit(self.path)
        if url.path == '/':
            query = parse_qs(url.query)
            self.stock(query.get('q', [''])[0][:120], 'Buchung gespeichert.' if 'gebucht' in query else '')
        elif url.path == '/geraet':
            sent = 'Änderung gespeichert. Der Dienstneustart wurde angefordert.' if url.query == 'gesendet=1' else ''
            self.device(sent)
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
        length = self.headers.get('Content-Length', '')
        if (self.headers.get_content_type() != 'application/x-www-form-urlencoded'
                or not re.fullmatch(r'[0-9]{1,5}', length) or int(length) > 8192):
            self.page('Ungültige Anfrage', '', 400)
            return
        try:
            form = parse_qs(self.rfile.read(int(length)).decode(), max_num_fields=32)
        except ValueError:
            self.page('Ungültige Anfrage', '', 400)
            return
        if not secrets.compare_digest(form.get('csrf', [''])[0].encode(), self.server.csrf.encode()):
            self.page('Anfrage abgelehnt', '<p>Bitte die Seite neu laden.</p>', 403)
            return
        if self.path == '/buchen':
            self.book(form)
        elif self.path in ('/einstellungen', '/neustart'):
            self.apply_settings(form)
        else:
            self.page('Seite nicht gefunden', '', 404)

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
            result = apply_inventory_action(self.server.store, defer_lookup, payload)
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


def defer_lookup(ean, *, scanned=False):
    # The scanner app discovers new products through its periodic stock lookup.
    return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--settings', type=Path, required=True)
    parser.add_argument('--password-file', type=Path, required=True)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8080)
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    password = args.password_file.read_text().strip()
    if len(password) < 16:
        parser.error('Das Admin-Passwort muss mindestens 16 Zeichen haben.')
    data = Path(config.get('data_dir', '/var/lib/barcode-vorrat'))
    data.mkdir(parents=True, exist_ok=True)
    with HTTPServer((args.host, args.port), Admin) as server:
        server.config_path = args.config
        server.settings = args.settings
        server.csrf = secrets.token_urlsafe()
        server.authorization = b'Basic ' + base64.b64encode(f'admin:{password}'.encode())
        server.store = Store(data / 'inventory.sqlite3')
        try:
            server.serve_forever()
        finally:
            server.store.db.close()


if __name__ == '__main__':
    main()
