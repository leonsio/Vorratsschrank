#!/usr/bin/env python3
import argparse
import errno
import logging
import queue
import signal
import threading
import time
from collections import deque
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path
from datetime import date
from screens import Screen
from admin import load_config
from store import Store, valid_ean
from images import Images, LookupCancelled
from interfaces import Interfaces
from inventory_api import apply_inventory_action
from uart import decode_scan, uart_scanner


IDLE_TIMEOUT = 60
RETRIGGER_DELAY = 0.75
LOOKUP_TICK = 30
LOOKUP_RETRY = 3600
LOOKUP_REFRESH = 30 * 86400
LOOKUP_FALLBACK_REFRESH = 86400


def usb_scanner(path, events, stop):
    from evdev import InputDevice, ecodes
    import select

    digit_keys = {
        getattr(ecodes, f'KEY_{prefix}{digit}'): str(digit)
        for prefix in ('', 'KP')
        for digit in range(10)
    }
    enter_keys = {ecodes.KEY_ENTER, ecodes.KEY_KPENTER}
    modifiers = {getattr(ecodes, 'KEY_' + side + name)
                 for side in ('LEFT', 'RIGHT')
                 for name in ('SHIFT', 'ALT', 'CTRL', 'META')}
    while not stop.is_set():
        dev = None
        try:
            dev = InputDevice(path)
            dev.grab()
            logging.info('USB-Scanner bereit: %s (%s)', dev.name, path)
            events.put(('status', 'Scanner bereit'))
            buf, last, start = '', 0, 0
            invalid = False
            held_modifiers = set()
            while not stop.is_set():
                if not select.select([dev.fd], [], [], .2)[0]:
                    continue
                for ev in dev.read():
                    if ev.type != ecodes.EV_KEY:
                        continue
                    if ev.code in modifiers:
                        if ev.value == 1:
                            held_modifiers.add(ev.code)
                        elif ev.value == 0:
                            held_modifiers.discard(ev.code)
                        continue
                    if ev.value != 1:
                        continue
                    now = time.monotonic()
                    if now - last > 2:
                        buf, invalid, start = '', False, 0
                    last = now
                    if ev.code in enter_keys:
                        if start:
                            events.put(('scan', ('' if invalid else buf, start)))
                        buf, invalid, start = '', False, 0
                        continue
                    if not start:
                        start = now
                    # German USB keyboards use the same unmodified digit keycodes.
                    # Shift on the number row sends punctuation, not a digit.
                    if ev.code in digit_keys and not held_modifiers and len(buf) < 14:
                        buf += digit_keys[ev.code]
                    else:
                        invalid = True
        except Exception:
            logging.exception('Scanner getrennt oder nicht zugreifbar')
            events.put(('status', 'Scanner fehlt'))
            stop.wait(2)
        finally:
            if dev is not None:
                dev.close()


class ScannerTrigger:
    def __init__(self, pin):
        import RPi.GPIO as gpio

        self.gpio, self.pin = gpio, pin
        gpio.setmode(gpio.BCM)
        self.set_active(False)

    def set_active(self, active):
        if active:
            self.gpio.setup(self.pin, self.gpio.OUT, initial=self.gpio.LOW)
        else:
            self.gpio.setup(self.pin, self.gpio.IN, pull_up_down=self.gpio.PUD_OFF)


class Hardware:
    def __init__(self, config):
        from vendor import st7796
        from gpiozero import DigitalOutputDevice
        import smbus
        self.config = config
        self.lcd = st7796.ST7796(config)
        self.bus = smbus.SMBus(1)
        self.reset = DigitalOutputDevice(config.get('touch_rst', 17), initial_value=True)
        self.reset.off()
        time.sleep(.01)
        self.reset.on()
        time.sleep(.05)
        self.address = config.get('touch_address', 0x38)
        self.touch_error = False
        self.touch_configured = False
        self.down = False

    def show(self, image):
        self.lcd.show_image(image)

    def set_display_sleep(self, sleeping):
        self.lcd.set_sleep(sleeping)

    def tap(self):
        try:
            if not self.touch_configured:
                self.bus.write_byte_data(self.address, 0xA4, 0x00)  # polling mode
                self.touch_configured = True
            b = self.bus.read_i2c_block_data(self.address, 0x02, 5)
        except OSError as error:
            if error.errno not in (errno.EIO, getattr(errno, "EREMOTEIO", 121), errno.ENXIO, errno.ETIMEDOUT):
                raise
            if not self.touch_error:
                logging.warning('Touch-I²C an 0x%02x vorübergehend nicht erreichbar: %s',
                                self.address, error)
            self.touch_error = True
            return None
        if self.touch_error:
            logging.info('Touch-I²C wieder erreichbar')
            self.touch_error = False
        down = bool(b[0] & 0x0F)
        fresh = down and not self.down
        self.down = down
        if fresh:
            x, y = ((b[1] & 15) << 8) | b[2], ((b[3] & 15) << 8) | b[4]
            if self.config.get('touch_swap_xy', False):
                x, y = y, x
            if self.config.get('touch_flip_x', False):
                x = 319 - x
            if self.config.get('touch_flip_y', False):
                y = 479 - y
            if 0 <= x < 320 and 0 <= y < 480:
                return x, y

    def close(self):
        self.lcd.bl_DutyCycle(0)
        self.lcd.SPI.close()
        for pin in (self.lcd.GPIO_RST_PIN, self.lcd.GPIO_DC_PIN, self.lcd.GPIO_BL_PIN, self.reset):
            pin.close()
        self.bus.close()


class App:
    def __init__(self, store, images, events, set_trigger=None):
        self.store, self.images, self.events = store, images, events
        self.set_trigger = set_trigger
        self.retrigger_at = None
        self.mode, self.since = None, time.monotonic()
        self.last_scan_activity = self.last_display_activity = self.since
        self.display_sleeping = False
        self.ean, self.message, self.scanned_date = '', '', None
        self.scan_completed = False
        self.status = 'Scanner verbinden …'
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.pending = {}
        self.next_lookup = self.since
        self.next_queue_poll = self.since
        self.index_queue = deque()
        self.indexing_product = None
        self.index_total = None
        self.inventory_query = ''
        self.detail_lookup_message = ''
        self.screen, self.page = 'home', 0
        self.actions = None
        self.filter_category, self.scan_category = None, store.default_category()
        self.scan_timeout = store.setting('scan_timeout', IDLE_TIMEOUT)
        self.display_timeout = store.setting('display_timeout', IDLE_TIMEOUT)

    def tap(self, x, y):
        self.last_display_activity = time.monotonic()
        if self.display_sleeping:
            self.display_sleeping = False
            return
        if self.mode is not None:
            self.last_scan_activity = self.last_display_activity
        if self.actions is None:
            self.render()
        for (left, top, right, bottom), action in self.actions:
            if left <= x <= right and top <= y <= bottom:
                action()
                self.actions = None
                break

    def go(self, screen):
        if screen == 'scan_categories':
            self.retrigger_at = None
            if self.set_trigger is not None:
                self.set_trigger(False)
        if self.screen == 'scan_categories' and screen == 'scan':
            self.since = time.monotonic()
            if self.set_trigger is not None:
                self.set_trigger(True)
        self.screen, self.page = screen, 0
        self.actions = None

    def start_scan(self, mode):
        self.mode, self.since = mode, self.last_display_activity
        self.last_scan_activity = self.since
        self.ean, self.message = '', 'Barcode scannen'
        self.scan_category = self.store.default_category()
        self.go('scan')
        if self.set_trigger is not None:
            self.set_trigger(True)

    def end_scan(self):
        self.retrigger_at = None
        if self.set_trigger is not None:
            self.set_trigger(False)
        self.mode = None
        self.go('home')

    def expire_scan(self):
        now = time.monotonic()
        if self.mode is not None and now - self.last_scan_activity >= self.scan_timeout:
            self.end_scan()
            return True
        if self.retrigger_at is not None and now >= self.retrigger_at:
            self.retrigger_at = None
            self.set_trigger(True)
        return False

    def expire_display(self):
        if not self.display_sleeping and time.monotonic() - self.last_display_activity >= self.display_timeout:
            self.display_sleeping = True
            return True
        return False

    def lookup_complete(self, ean):
        return self.store.product(ean)['name'] != ean and self.images.cached(ean)

    def start_indexing(self):
        if self.indexing_product is not None or self.index_queue:
            return
        self.index_queue.extend(ean for ean, _ in self.store.items() if valid_ean(ean))
        self.index_total = len(self.index_queue)

    def refresh_stock(self):
        if self.pending:
            return
        now = time.monotonic()
        if now < self.next_queue_poll:
            return
        self.next_queue_poll = now + .5
        # Always claim existing requests before producing automatic work.
        job = self.store.claim_lookup()
        if job is None and self.index_queue:
            ean = self.index_queue.popleft()
            if self.queue_lookup(ean, manual=True, bulk=True):
                self.indexing_product = ean
            job = self.store.claim_lookup()
        if job is None and now >= self.next_lookup:
            self.next_lookup = now + LOOKUP_TICK
            history = self.store.lookup_history()
            wall_now = time.time()
            products = sorted(self.store.items(), key=lambda item: history.get(item[0], -1))
            for ean, _ in products:
                if not valid_ean(ean):
                    continue
                last = history.get(ean)
                item = self.store.product(ean)
                interval = LOOKUP_RETRY
                if self.lookup_complete(ean):
                    interval = (LOOKUP_REFRESH if item.get('name_source') not in (None, 'Open Food Facts')
                                and item.get('image_source') not in (None, 'Open Food Facts')
                                else LOOKUP_FALLBACK_REFRESH)
                if last is not None and wall_now - last < interval:
                    continue
                if self.queue_lookup(ean, periodic=True):
                    break
            job = self.store.claim_lookup()
        if job:
            self.run_lookup(job)

    def queue_lookup(self, ean, scanned=False, manual=False, periodic=False, bulk=False):
        if not valid_ean(ean):
            return False
        if not (manual or periodic):
            last = self.store.lookup_history().get(ean)
            if self.lookup_complete(ean) or (last is not None and time.time() - last < 300):
                return False
        priority = 2 if bulk else 3 if manual else 1 if scanned else 0
        return self.store.request_lookup(ean, priority)

    def run_lookup(self, job):
        ean = job['ean']
        self.pending[ean] = job
        item = self.store.product(ean)
        keep_shop_image = item.get('image_source') not in (None, '', 'Open Food Facts', 'Unbekannt (Altbestand)')
        options = dict(replace_image=job['priority'] != 1, preserve_shop_image=keep_shop_image)
        if self.images.kwery_key:
            # Do not use paid calls on already complete, verified shop products.
            options['allow_kwery'] = (not self.lookup_complete(ean) or not keep_shop_image
                                      or item.get('name_source') in (None, '', 'Open Food Facts'))
        future = self.pool.submit(self.images.lookup, ean, **options)

        def done(task):
            try:
                metadata = task.result()
                status = 'Produktsuche abgeschlossen.' if metadata else 'Keine neuen Produktdaten gefunden.'
            except (CancelledError, LookupCancelled):
                return  # The persistent job will be retried after restart.
            except Exception:
                logging.exception('Produktsuche fehlgeschlagen')
                metadata, status = {}, 'Produktsuche fehlgeschlagen.'
            self.events.put(('product', (ean, metadata, status)))

        future.add_done_callback(done)

    def handle(self, kind, data):
        self.actions = None
        if kind == 'status':
            self.status = data
        elif kind == 'product':
            ean, metadata, status = data
            job = self.pending.pop(ean, None)
            if ean == self.indexing_product:
                self.indexing_product = None
            retry_at = metadata.pop('_lookup_retry_at', None)
            if metadata:
                self.store.save_metadata(ean, metadata)
            else:
                self.store.revision += 1
            if job:
                self.store.finish_lookup(ean, job['requested'], status, retry_at=retry_at)
                if retry_at is not None and job.get('retry_count', 0) == 0:
                    logging.info('EAN %s: erneute Suche frühestens %s', ean,
                                 time.strftime('%d.%m. %H:%M:%S', time.localtime(retry_at)))
            if self.screen == 'detail' and ean == self.selected[0]:
                self.detail_lookup_message = self.store.lookup_state(ean)
        elif kind == 'scan':
            code, started = data
            self.expire_scan()
            if self.screen != 'scan' or started < self.since:
                return
            self.last_scan_activity = self.last_display_activity = time.monotonic()
            if self.set_trigger is not None:
                self.set_trigger(False)
                self.retrigger_at = self.last_scan_activity + RETRIGGER_DELAY
            code, best_before = decode_scan(code)
            self.scan_completed = False
            if not code:
                self.ean, self.message = '', 'Ungültige EAN'
                return
            self.ean = code = self.store.barcode_key(code)
            self.scanned_date = best_before
            qty, changed = self.store.change(code, self.mode, self.scan_category, best_before)
            self.scan_completed = changed
            if changed:
                self.message = f'Bestand hier: {qty}'
            else:
                self.message = 'Kein passendes MHD' if best_before else 'Hier nicht im Bestand'
            self.queue_lookup(code, scanned=True)

    def paginate(self, values, size):
        count = max(1, (len(values) + size - 1) // size)
        self.page = min(self.page, count - 1)
        return self.page, count, values[self.page*size:(self.page+1)*size]

    def set_page(self, page):
        self.page = page

    def category_name(self, category_id):
        if category_id is None:
            return 'Alle Kategorien'
        return next(c['name'] for c in self.store.categories() if c['id'] == category_id)

    def select_category(self, purpose, category):
        if purpose == 'scan_categories':
            self.scan_category = category['id']
            self.ean, self.message = '', 'Barcode scannen'
            self.go('scan')
        elif purpose == 'filter_categories':
            self.filter_category = category['id']
            self.go('inventory')
        elif purpose == 'default_categories':
            self.store.set_default_category(category['id'])
            self.go('settings')
        else:
            self.selected_category = category['id']
            self.go('category')

    def set_inventory_query(self, value):
        self.inventory_query, self.page = value, 0

    def search_inventory(self):
        self.open_editor('Bestand suchen', 'Name, Marke oder EAN', 'text', self.inventory_query,
                         self.set_inventory_query, 80, save_label='Suchen')

    def refresh_selected(self):
        ean, _ = self.selected
        if not valid_ean(ean):
            self.detail_lookup_message = 'Ungültige EAN'
            return
        try:
            self.queue_lookup(ean, manual=True)
            self.detail_lookup_message = 'Produktsuche in Warteschlange …'
        except ValueError:
            self.detail_lookup_message = 'Suche ausgelastet. Erneut versuchen.'

    def open_item(self, ean, category):
        self.inventory_page = self.page
        self.selected = ean, category
        self.detail_lookup_message = ''
        self.queue_lookup(ean)
        self.go('detail')

    def return_inventory(self):
        self.go('inventory')
        self.set_page(self.inventory_page)

    def confirm_item(self):
        def remove():
            self.store.delete(*self.selected)
            self.return_inventory()

        ean, category = self.selected
        name = self.store.product(ean)['name']
        self.dialog = ('Produkt löschen', f'„{name}“ aus „{self.category_name(category)}“ entfernen?',
                       remove, lambda: self.go('detail'))
        self.go('confirm')

    def confirm_category(self):
        category = self.selected_category

        def remove():
            self.store.delete_category(category)
            if self.filter_category == category:
                self.filter_category = None
            self.go('categories')

        self.dialog = ('Kategorie löschen', 'Produkte werden nach „Ohne Kategorie“ verschoben.',
                       remove, lambda: self.go('category'))
        self.go('confirm')

    def accept_confirmation(self):
        self.dialog[2]()

    def open_editor(self, title, hint, kind, value, callback, limit, **options):
        self.editor_title, self.editor_hint, self.editor_kind = title, hint, kind
        self.editor_value, self.editor_callback, self.editor_limit = value, callback, limit
        self.editor_error, self.shift = '', False
        self.replace_input = kind != 'text'
        self.editor_return = options.get('target', self.screen)
        self.editor_save_label = options.get('save_label', 'Speichern')
        self.go('editor')

    def type_char(self, char):
        if self.replace_input:
            self.editor_value = ''
            self.replace_input = False
        if len(self.editor_value) < self.editor_limit:
            self.editor_value += char
        self.editor_error = ''

    def clear_input(self):
        self.editor_value, self.editor_error, self.replace_input = '', '', False

    def backspace(self):
        self.editor_value = self.editor_value[:-1]
        self.editor_error, self.replace_input = '', False

    def toggle_shift(self):
        self.shift = not self.shift

    def editor_cancel(self):
        self.go(self.editor_return)

    def editor_display(self):
        value = self.editor_value
        if self.editor_kind == 'date':
            return '.'.join(part for part in (value[:2], value[2:4], value[4:]) if part) or 'TT.MM.JJJJ'
        if self.editor_kind == 'text' and len(value) > 19:
            return '…' + value[-19:]
        return value or '—'

    def save_editor(self):
        try:
            self.editor_callback(self.editor_value.strip())
        except ValueError as error:
            self.editor_error = str(error)
        else:
            self.editor_cancel()

    def edit_category(self, category):
        self.open_editor('Kategorie', 'Name der Kategorie', 'text',
                         self.category_name(category)[:40] if category else '',
                         lambda value: self.store.save_category(value, category), 40, target='categories')

    def edit_name(self):
        ean, _ = self.selected
        current = self.store.product(ean)['name']
        self.open_editor('Produktname', 'Leer: Name aus der Datenquelle', 'text',
                         '' if current == ean else current[:80],
                         lambda value: self.store.edit_product(ean, 'custom_name', value or None), 80)

    def edit_timeout(self, key, title):
        def save(value):
            if not value or not 5 <= int(value) <= 3600:
                raise ValueError('5–3600 Sekunden eingeben')
            self.store.save_setting(key, int(value))
            setattr(self, key, int(value))

        self.open_editor(title, '5 bis 3600 Sekunden', 'number', str(getattr(self, key)), save, 4)

    def edit_shelf_life(self):
        ean, _ = self.selected
        days = self.store.product(ean).get('shelf_life_days')
        self.open_editor('Haltbarkeit', 'Typische Anzahl Tage', 'number', str(days or ''),
                         lambda value: self.store.edit_product(ean, 'shelf_life_days', int(value) if value else None), 5)

    @staticmethod
    def format_date(value):
        return date.fromisoformat(value).strftime('%d.%m.%Y')

    def edit_date(self, old):
        def save(value):
            if value:
                try:
                    if len(value) != 8:
                        raise ValueError()
                    value = date(int(value[4:]), int(value[2:4]), int(value[:2])).isoformat()
                except ValueError as error:
                    raise ValueError('Datum als TT.MM.JJJJ eingeben') from error
            self.store.set_best_before(*self.selected, old, value or None)

        self.open_editor('MHD', 'Datum für ein Stück · leer erlaubt', 'date',
                         self.format_date(old).replace('.', '') if old else '', save, 8)

    def render(self):
        screen = Screen(self)
        image = screen.render()
        self.actions = screen.actions
        return image


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default='config.json')
    parser.add_argument('--settings', type=Path)
    parser.add_argument('--preview', action='store_true', help='Nur Menü als PNG rendern, keine Hardware')
    args = parser.parse_args()
    config = load_config(Path(args.config), args.settings)
    root = Path(config.get('data_dir', '/var/lib/barcode-vorrat'))
    root.mkdir(parents=True, exist_ok=True)
    events, stop = queue.Queue(), threading.Event()
    app = App(Store(root/'inventory.sqlite3'),
              Images(root/'images', config.get('lookup_contact', ''), config.get('shop_lookup', True),
                     throttle=True, stop=stop, web_search=config.get('web_search'),
                     kwery=config.get('kwery')), events)
    if args.preview:
        app.render().save('preview.png')
        app.pool.shutdown()
        app.store.db.close()
        return
    app.store.reset_lookup_queue()
    if config.get('scanner_mode', 'uart') != 'uart' and config.get('scanner_gpio_trigger', False):
        trigger = ScannerTrigger(config.get('scanner_trigger_gpio', 26))
        app.set_trigger = trigger.set_active
    hardware = Hardware(config)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    if config.get('scanner_mode', 'uart') == 'uart':
        active = threading.Event()
        app.set_trigger = lambda enabled: active.set() if enabled else active.clear()
        target, arguments = uart_scanner, (config, events, stop, active)
    else:
        target, arguments = usb_scanner, (config['scanner'], events, stop)
    worker = threading.Thread(target=target, args=arguments, daemon=True)
    requests = queue.Queue(maxsize=16)

    def submit(payload, result):
        try:
            requests.put_nowait((payload, result))
        except queue.Full:
            return False
        return True

    interfaces = Interfaces(config, app.store, app.images.root, submit)
    worker.start()
    dirty = False
    data_version = app.store.data_version()
    try:
        hardware.show(app.render())
        app.last_display_activity = time.monotonic()
        while not stop.is_set():
            version = app.store.data_version()
            if version != data_version:
                data_version = version
                app.store.revision += 1
                dirty = True
            app.refresh_stock()
            dirty = app.expire_scan() or dirty
            if app.expire_display():
                hardware.set_display_sleep(True)
            tap = hardware.tap()
            if tap:
                was_sleeping = app.display_sleeping
                app.tap(*tap)
                if was_sleeping:
                    hardware.set_display_sleep(False)
                dirty = True
            while True:
                try:
                    kind, data = events.get_nowait()
                except queue.Empty:
                    break
                app.handle(kind, data)
                dirty = True
            try:
                payload, result = requests.get_nowait()
            except queue.Empty:
                pass
            else:
                if result.set_running_or_notify_cancel():
                    try:
                        reply = apply_inventory_action(app.store, app.queue_lookup, payload)
                        interfaces.refresh()
                        dirty = True
                    except ValueError as error:
                        reply = {'error': str(error)}
                    except Exception:
                        logging.exception('REST-Buchung fehlgeschlagen')
                        reply = {'error': 'Buchungsstatus unklar. Bestand aktualisieren.'}
                    result.set_result(reply)
            interfaces.refresh()
            if dirty and not app.display_sleeping:
                hardware.show(app.render())
                dirty = False
            stop.wait(.03)
    finally:
        if app.set_trigger is not None:
            app.set_trigger(False)
        stop.set()
        worker.join(timeout=2)
        interfaces.close()
        hardware.close()
        app.pool.shutdown(wait=False, cancel_futures=True)
        app.store.db.close()


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    main()
