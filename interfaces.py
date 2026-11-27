"""Inventory interfaces for Home Assistant."""
import hmac
import json
import logging
import threading
from concurrent.futures import Future, TimeoutError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from images import product_image
from store import valid_ean


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


class Rest:
    def __init__(self, config, images, submit=None):
        self.inventory = b'{}'
        token = config.get('token', '')
        self.authorization = ('Bearer ' + token).encode() if token else b''
        submit = submit if token else None
        self.writable = submit is not None
        public_images = config.get('public_images', False)
        service = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path = urlsplit(self.path).path
                image = path.startswith('/api/v1/images/') and path.endswith('.jpg')
                supplied = self.headers.get('Authorization', '').encode()
                if service.authorization and not (image and public_images) and not hmac.compare_digest(
                        service.authorization, supplied):
                    self.send_error(401)
                    return
                if path == '/api/v1/inventory':
                    self.reply(service.inventory, 'application/json; charset=utf-8', 'no-store')
                elif image and valid_ean(code := path[len('/api/v1/images/'):-4]):
                    try:
                        data = product_image(images, code).read_bytes()
                    except FileNotFoundError:
                        self.send_error(404)
                    else:
                        self.reply(data, 'image/jpeg', 'private, max-age=300')
                else:
                    self.send_error(404)

            def do_POST(self):
                if urlsplit(self.path).path != '/api/v1/inventory':
                    self.send_error(404)
                    return
                if not submit or not hmac.compare_digest(
                        service.authorization, self.headers.get('Authorization', '').encode()):
                    self.send_error(401)
                    return
                try:
                    self.connection.settimeout(5)
                    size = int(self.headers.get('Content-Length', '0'))
                    if not 0 < size <= 4096:
                        raise ValueError()
                    payload = json.loads(self.rfile.read(size))
                    if not isinstance(payload, dict):
                        raise ValueError()
                except (ValueError, OSError):
                    self.send_error(400)
                    return
                result = Future()
                if not submit(payload, result):
                    self.send_error(503)
                    return
                try:
                    data = result.result(timeout=5)
                except TimeoutError:
                    if result.cancel():
                        self.send_error(503)
                        return
                    data = result.result()
                status = 400 if 'error' in data else 200
                self.reply(encode(data), 'application/json; charset=utf-8', 'no-store', status)

            def reply(self, data, content_type, cache, status=200):
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', cache)
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer((config.get('host', '127.0.0.1'), int(config.get('port', 8765))), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        logging.info('REST bereit auf %s:%s', *self.server.server_address[:2])

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class Mqtt:
    def __init__(self, config):
        import paho.mqtt.client as mqtt

        self.config = config
        self.prefix = config.get('topic', 'barcode-vorrat').strip('/')
        if not self.prefix or any(char in self.prefix for char in '+#\x00'):
            raise ValueError('Ungültiges MQTT-Topic')
        self.device_id = config.get('device_id', 'barcode_vorrat')
        self.inventory = self.summary = b'{}'
        self.lock = threading.Lock()
        self.connected = False
        args = dict(client_id=self.device_id)
        if hasattr(mqtt, 'CallbackAPIVersion'):
            args['callback_api_version'] = mqtt.CallbackAPIVersion.VERSION2
        self.client = mqtt.Client(**args)
        if config.get('username'):
            self.client.username_pw_set(config['username'], config.get('password'))
        if config.get('tls'):
            self.client.tls_set(ca_certs=config.get('ca_certs') or None)
        self.client.will_set(self.prefix + '/availability', 'offline', qos=1, retain=True)
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect

    def start(self):
        self.client.connect_async(self.config['host'], int(self.config.get('port', 1883)), keepalive=30)
        self.client.loop_start()

    def on_connect(self, client, userdata, flags, reason, *extra):
        if reason != 0:
            logging.warning('MQTT-Verbindung abgelehnt: %s', reason)
            return
        if self.config.get('discovery', True):
            root = self.config.get('discovery_prefix', 'homeassistant').strip('/')
            client.publish(f'{root}/sensor/{self.device_id}/stock/config', encode({
                'name': 'Vorrat Stückzahl', 'unique_id': self.device_id + '_stock',
                'state_topic': self.prefix + '/summary', 'value_template': '{{ value_json.total_quantity }}',
                'json_attributes_topic': self.prefix + '/summary',
                'availability_topic': self.prefix + '/availability', 'icon': 'mdi:food-apple',
            }), qos=1, retain=True)
        with self.lock:
            self.connected = True
            self.publish()
            client.publish(self.prefix + '/availability', 'online', qos=1, retain=True)

    def on_disconnect(self, *_):
        with self.lock:
            self.connected = False

    def publish(self):
        self.client.publish(self.prefix + '/inventory', self.inventory, qos=1, retain=True)
        self.client.publish(self.prefix + '/summary', self.summary, qos=1, retain=True)

    def update(self, inventory, summary):
        with self.lock:
            self.inventory, self.summary = inventory, summary
            if self.connected:
                self.publish()

    def close(self):
        if self.connected:
            try:
                self.client.publish(self.prefix + '/availability', 'offline', qos=1, retain=True).wait_for_publish(1)
            except RuntimeError:
                pass
        self.client.disconnect()
        self.client.loop_stop()


class Interfaces:
    def __init__(self, config, store, images, submit=None):
        self.rest = self.mqtt = None
        self.store, self.images = store, images
        self.revision = None
        rest, mqtt = config.get('rest', {}), config.get('mqtt', {})
        if rest.get('enabled'):
            try:
                self.rest = Rest(rest, images, submit)
            except (OSError, ValueError):
                logging.exception('REST konnte nicht gestartet werden')
        if mqtt.get('enabled'):
            try:
                self.mqtt = Mqtt(mqtt)
            except (ImportError, KeyError, OSError, ValueError):
                logging.exception('MQTT konnte nicht gestartet werden')
                self.mqtt = None
        self.refresh()
        if self.rest:
            self.rest.start()
        if self.mqtt:
            try:
                self.mqtt.start()
            except (KeyError, OSError, ValueError):
                logging.exception('MQTT konnte nicht gestartet werden')
                self.mqtt = None

    def refresh(self):
        if self.revision == self.store.revision or (self.rest is None and self.mqtt is None):
            return
        items = self.store.inventory()
        totals = dict.fromkeys((c['id'] for c in self.store.categories()), 0)
        for item in items:
            totals[item['category_id']] += item['quantity']
            ean = item['ean']
            image = product_image(self.images, ean)
            try:
                version = image.stat().st_mtime_ns
            except FileNotFoundError:
                version = None
            if version is not None and image.name.endswith('.manual.jpg'):
                item.update(image_source='Manuell', image_source_url='', image_url='')
            elif version is not None and not item.get('image_source'):
                item['image_source'] = 'Unbekannt (Altbestand)'
            item['image_path'] = f'/api/v1/images/{ean}.jpg' if version is not None else None
            item['image_version'] = str(version) if version is not None else None
        categories = self.store.categories()
        for category in categories:
            category['quantity'] = totals[category['id']]
        summary = {'total_quantity': sum(totals.values()), 'product_count': len({i['ean'] for i in items}),
                   'categories': categories}
        inventory = encode(dict(summary, items=items, default_category_id=self.store.default_category(), writable=bool(self.rest and self.rest.writable)))
        if self.rest:
            self.rest.inventory = inventory
        if self.mqtt:
            self.mqtt.update(inventory, encode(summary))
        self.revision = self.store.revision

    def close(self):
        if self.rest:
            self.rest.close()
        if self.mqtt:
            self.mqtt.close()
