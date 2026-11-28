import json
import re
import sqlite3
import time

from images import valid_product_name
from datetime import date


def valid_ean(code):
    if not re.fullmatch(r'(?:[0-9]{8}|[0-9]{12,14})', code):
        return False
    return (sum(int(n) * (3 if i % 2 == 0 else 1)
                for i, n in enumerate(reversed(code[:-1]))) + int(code[-1])) % 10 == 0


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, normalized TEXT UNIQUE
            );
            INSERT OR IGNORE INTO categories VALUES (1, 'Ohne Kategorie', NULL);
            CREATE TABLE IF NOT EXISTS products (
                ean TEXT PRIMARY KEY, metadata TEXT NOT NULL DEFAULT '{}',
                custom_name TEXT, shelf_life_days INTEGER
            );
            CREATE TABLE IF NOT EXISTS stock (
                ean TEXT REFERENCES products NOT NULL, category_id INTEGER REFERENCES categories NOT NULL,
                best_before TEXT NOT NULL DEFAULT '', quantity INTEGER NOT NULL CHECK(quantity > 0),
                PRIMARY KEY (ean, category_id, best_before)
            );
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS lookup_queue (
                ean TEXT PRIMARY KEY, priority INTEGER NOT NULL, requested INTEGER NOT NULL,
                running INTEGER NOT NULL DEFAULT 0,
                not_before REAL NOT NULL DEFAULT 0, retry_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS lookup_history (
                ean TEXT PRIMARY KEY, attempted REAL NOT NULL, status TEXT NOT NULL
            );
        """)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in self.db.execute('PRAGMA table_info(lookup_queue)')}
            if 'not_before' not in columns:
                self.db.execute('ALTER TABLE lookup_queue ADD COLUMN not_before REAL NOT NULL DEFAULT 0')
            if 'retry_count' not in columns:
                self.db.execute('ALTER TABLE lookup_queue ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0')
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='inventory' AND type='table'").fetchone():
                self.db.execute('INSERT OR IGNORE INTO products(ean) SELECT ean FROM inventory')
                self.db.execute('INSERT INTO stock(ean, category_id, quantity) SELECT ean, 1, quantity FROM inventory')
                self.db.execute('DROP TABLE inventory')
        self.revision = 0

    def request_lookup(self, ean, priority):
        if not valid_ean(ean):
            return False
        with self.db:
            # One request per EAN; higher priority can promote a pending or active job.
            self.db.execute("""
                INSERT INTO lookup_queue(ean, priority, requested) VALUES (?, ?, ?)
                ON CONFLICT(ean) DO UPDATE SET priority=excluded.priority, requested=excluded.requested,
                    not_before=0, retry_count=0
                WHERE excluded.priority > lookup_queue.priority
            """, (ean, priority, time.time_ns()))
        return True

    def request_all_lookups(self):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            codes = [row[0] for row in self.db.execute('SELECT DISTINCT ean FROM stock ORDER BY ean')
                     if valid_ean(row[0])]
            now = time.time_ns()
            self.db.executemany("""
                INSERT INTO lookup_queue(ean, priority, requested) VALUES (?, 2, ?)
                ON CONFLICT(ean) DO UPDATE SET priority=excluded.priority, requested=excluded.requested,
                    not_before=0, retry_count=0
                WHERE lookup_queue.priority < 2
            """, [(ean, now + i) for i, ean in enumerate(codes)])
        return len(codes)

    def lookup_queue_count(self, bulk=False):
        return self.db.execute('SELECT COUNT(*) FROM lookup_queue' +
                               (' WHERE priority>=2' if bulk else '')).fetchone()[0]

    def reset_lookup_queue(self):
        with self.db:
            # Drop legacy periodic jobs and scheduled retries, retain initial/manual jobs.
            self.db.execute('DELETE FROM lookup_queue WHERE priority=0 OR retry_count>0')
            self.db.execute('UPDATE lookup_queue SET running=0, not_before=0 WHERE running=1')

    def claim_lookup(self):
        # Only the scanner service consumes the queue.
        if not self.db.execute('SELECT 1 FROM lookup_queue WHERE running=0 AND not_before<=? LIMIT 1',
                               (time.time(),)).fetchone():
            return None
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            row = self.db.execute('SELECT * FROM lookup_queue WHERE running=0 AND not_before<=? '
                                  'ORDER BY priority DESC, requested ASC LIMIT 1', (time.time(),)).fetchone()
            if row:
                self.db.execute('UPDATE lookup_queue SET running=1 WHERE ean=?', (row['ean'],))
        return dict(row) if row else None

    def finish_lookup(self, ean, requested, status):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            self.db.execute('INSERT OR REPLACE INTO lookup_history VALUES (?, ?, ?)',
                            (ean, time.time(), status))
            self.db.execute('DELETE FROM lookup_queue WHERE ean=? AND requested=?', (ean, requested))
            # Preserve a separately requested higher-priority manual job.
            self.db.execute('UPDATE lookup_queue SET running=0 WHERE ean=?', (ean,))

    def lookup_state(self, ean):
        row = self.db.execute('SELECT running, not_before FROM lookup_queue WHERE ean=?', (ean,)).fetchone()
        if row:
            if row[0]:
                return 'Produktsuche läuft …'
            if row[1] > time.time():
                return 'Weitere Suche ab ' + time.strftime('%d.%m. %H:%M', time.localtime(row[1]))
            return 'Produktsuche in Warteschlange …'
        row = self.db.execute('SELECT status FROM lookup_history WHERE ean=?', (ean,)).fetchone()
        return row[0] if row else ''

    def lookup_queued(self, ean):
        return bool(self.db.execute('SELECT 1 FROM lookup_queue WHERE ean=?', (ean,)).fetchone())

    def lookup_running(self):
        return bool(self.db.execute('SELECT 1 FROM lookup_queue WHERE running=1 LIMIT 1').fetchone())

    def lookup_history(self):
        return dict(self.db.execute('SELECT ean, attempted FROM lookup_history'))

    def data_version(self):
        return self.db.execute("PRAGMA data_version").fetchone()[0]

    def categories(self):
        return [dict(row) for row in self.db.execute(
            'SELECT id, name FROM categories ORDER BY id != 1, normalized')]

    def default_category(self):
        row = self.db.execute(
            "SELECT c.id FROM settings s JOIN categories c ON s.value=c.id WHERE s.key='default_category'"
        ).fetchone()
        return row[0] if row else 1

    def set_default_category(self, category_id):
        if not self.db.execute('SELECT 1 FROM categories WHERE id=?', (category_id,)).fetchone():
            raise ValueError('Kategorie existiert nicht')
        self.save_setting('default_category', category_id)
        self.revision += 1

    def save_category(self, name, category_id=None):
        name = name.strip()
        if not name or len(name) > 40 or name.casefold() == 'ohne kategorie':
            raise ValueError('Anderen Namen eingeben')
        if category_id == 1:
            raise ValueError('„Ohne Kategorie“ ist fest vorgegeben')
        try:
            with self.db:
                if category_id is None:
                    self.db.execute('INSERT INTO categories(name, normalized) VALUES (?, ?)', (name, name.casefold()))
                else:
                    self.db.execute('UPDATE categories SET name=?, normalized=? WHERE id=?',
                                    (name, name.casefold(), category_id))
        except sqlite3.IntegrityError as error:
            raise ValueError('Name bereits vergeben') from error
        self.revision += 1

    def delete_category(self, category_id):
        if category_id == 1:
            raise ValueError('„Ohne Kategorie“ ist fest vorgegeben')
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for row in self.db.execute('SELECT * FROM stock WHERE category_id=?', (category_id,)).fetchall():
                self.add_lot(row['ean'], 1, row['best_before'], row['quantity'])
            self.db.execute('DELETE FROM stock WHERE category_id=?', (category_id,))
            self.db.execute('DELETE FROM categories WHERE id=?', (category_id,))
            self.db.execute("DELETE FROM settings WHERE key='default_category' AND value=?", (category_id,))
        self.revision += 1

    def add_lot(self, ean, category_id, best_before, quantity=1):
        self.db.execute("""
            INSERT INTO stock VALUES (?, ?, ?, ?) ON CONFLICT(ean, category_id, best_before)
            DO UPDATE SET quantity=quantity+excluded.quantity
        """, (ean, category_id, best_before, quantity))

    def remove_unit(self, ean, category_id, best_before):
        args = (ean, category_id, best_before)
        condition = ' WHERE ean=? AND category_id=? AND best_before=?'
        removed = self.db.execute('DELETE FROM stock' + condition + ' AND quantity=1', args).rowcount
        return removed or self.db.execute('UPDATE stock SET quantity=quantity-1' + condition, args).rowcount

    def barcode_key(self, code):
        # A GTIN-14 with zero padding may be the same consumer code as an EAN or UPC.
        variants = [code[-length:] for length in (8, 12, 13, 14)
                    if len(code) >= length and not code[:-length].strip('0') and valid_ean(code[-length:])]
        for variant in (code, *variants):
            if self.db.execute('SELECT 1 FROM products WHERE ean=?', (variant,)).fetchone():
                return variant
        return variants[0] if len(code) == 14 and variants else code

    def change(self, ean, mode, category_id=1, best_before=None, *, index_new=False):
        if not valid_ean(ean) or mode not in ('in', 'out'):
            raise ValueError('Ungültige EAN oder Aktion')
        if best_before:
            best_before = date.fromisoformat(best_before).isoformat()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if mode == 'in':
                inserted = self.db.execute('INSERT OR IGNORE INTO products(ean) VALUES (?)', (ean,)).rowcount
                self.add_lot(ean, category_id, best_before or '')
                if inserted and index_new:
                    self.db.execute('INSERT OR IGNORE INTO lookup_queue(ean,priority,requested) VALUES (?,1,?)',
                                    (ean, time.time_ns()))
            else:
                lots = self.lots(ean, category_id)
                if best_before:
                    matching = [lot for lot in lots if lot['best_before'] == best_before]
                    lots = matching or [lot for lot in lots if lot['best_before'] is None]
                if not lots:
                    return 0, False
                self.remove_unit(ean, category_id, lots[0]['best_before'] or '')
            quantity = self.db.execute(
                'SELECT COALESCE(SUM(quantity),0) FROM stock WHERE ean=? AND category_id=?',
                (ean, category_id)).fetchone()[0]
        self.revision += 1
        return quantity, True

    def lots(self, ean, category_id):
        return [dict(row) for row in self.db.execute("""
            SELECT NULLIF(best_before, '') AS best_before, quantity FROM stock
            WHERE ean=? AND category_id=? ORDER BY stock.best_before='', stock.best_before
        """, (ean, category_id))]

    def set_lot_quantity(self, ean, category_id, best_before, current, quantity):
        if type(quantity) is not int or not 0 <= quantity <= 999999:
            raise ValueError('Eine Menge von 0 bis 999999 eingeben.')
        key = (ean, category_id, best_before or '')
        condition = ' WHERE ean=? AND category_id=? AND best_before=? AND quantity=?'
        with self.db:
            if quantity:
                result = self.db.execute('UPDATE stock SET quantity=?' + condition, (quantity, *key, current))
            else:
                result = self.db.execute('DELETE FROM stock' + condition, (*key, current))
            if not result.rowcount:
                raise ValueError('Der Bestand hat sich geändert. Bitte die aktuelle Menge prüfen.')
        self.revision += 1

    def set_best_before(self, ean, category_id, old, new):
        if new:
            new = date.fromisoformat(new).isoformat()
        old, new = old or '', new or ''
        if old != new:
            with self.db:
                if not self.remove_unit(ean, category_id, old):
                    raise ValueError('Kein Stück vorhanden')
                self.add_lot(ean, category_id, new)
            self.revision += 1

    def delete(self, ean, category_id):
        with self.db:
            self.db.execute('DELETE FROM stock WHERE ean=? AND category_id=?', (ean, category_id))
        self.revision += 1

    def move(self, ean, category_id, target_category_id):
        if category_id == target_category_id:
            return
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            lots = self.lots(ean, category_id)
            if not lots:
                raise ValueError('Produkt ist hier nicht im Bestand')
            for lot in lots:
                self.add_lot(ean, target_category_id, lot['best_before'] or '', lot['quantity'])
            self.db.execute('DELETE FROM stock WHERE ean=? AND category_id=?', (ean, category_id))
        self.revision += 1

    def save_metadata(self, ean, metadata):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            row = self.db.execute('SELECT metadata FROM products WHERE ean=?', (ean,)).fetchone()
            previous = json.loads(row['metadata']) if row else {}
            # A partial response must not relabel an already known product name.
            if previous.get('name') and not valid_product_name(previous['name']):
                for key in ('name', 'source', 'source_url', 'name_source', 'name_source_url'):
                    previous.pop(key, None)
            if previous.get('name') and (not metadata.get('name') or (
                    previous.get('name_source') in ('idealo', 'Amazon', 'Kaufland', 'Tavato', 'Kizuna', 'Kocket', 'Dae-Yang', 'Websuche', 'Kwery/Amazon', 'Kwery/idealo', 'Amazon (EAN-Teilstring)', 'idealo (EAN-Teilstring)', 'Kaufland (EAN-Teilstring)', 'Tavato (EAN-Teilstring)', 'Websuche (EAN-Teilstring)')
                    and metadata.get('name_source') == 'Open Food Facts')):
                metadata = {k: v for k, v in metadata.items()
                            if k not in ('name', 'source', 'source_url', 'name_source', 'name_source_url')}
            metadata = {**previous, **metadata}
            self.db.execute('INSERT INTO products(ean, metadata) VALUES (?, ?) ON CONFLICT(ean) '
                            'DO UPDATE SET metadata=excluded.metadata', (ean, json.dumps(metadata)))
        self.revision += 1

    def edit_product(self, ean, field, value):
        if field not in ('custom_name', 'shelf_life_days'):
            raise ValueError('Unbekanntes Feld')
        if field == 'shelf_life_days' and value is not None and not 1 <= value <= 36500:
            raise ValueError('1–36500 Tage eingeben')
        with self.db:
            self.db.execute(f'UPDATE products SET {field}=? WHERE ean=?', (value, ean))
        self.revision += 1

    def custom_name(self, ean):
        row = self.db.execute('SELECT custom_name FROM products WHERE ean=?', (ean,)).fetchone()
        return row[0] if row else None

    def product(self, ean, row=None):
        if row is None:
            row = self.db.execute('SELECT * FROM products WHERE ean=?', (ean,)).fetchone()
        data = json.loads(row['metadata']) if row else {}
        data['ean'] = ean
        data['name'] = (row['custom_name'] if row else None) or valid_product_name(data.get('name')) or ean
        if row and row['shelf_life_days'] is not None:
            data['shelf_life_days'] = row['shelf_life_days']
        return data

    def items(self):
        return [tuple(row) for row in self.db.execute(
            'SELECT ean, SUM(quantity) FROM stock GROUP BY ean ORDER BY ean')]

    def inventory(self):
        result = []
        for row in self.db.execute("""
            SELECT p.*, c.id AS category_id, c.name AS category, SUM(s.quantity) AS quantity
            FROM stock s JOIN products p ON p.ean=s.ean JOIN categories c ON c.id=s.category_id
            GROUP BY p.ean, c.id
        """):
            item = self.product(row['ean'], row)
            item.update(category_id=row['category_id'], category=row['category'],
                        quantity=row['quantity'], lots=self.lots(row['ean'], row['category_id']))
            result.append(item)
        return sorted(result, key=lambda i: (i['category_id'] == 1, i['category'].casefold(), i['name'].casefold()))

    def setting(self, key, default):
        row = self.db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        return row[0] if row else default

    def save_setting(self, key, value):
        with self.db:
            self.db.execute('INSERT INTO settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                            (key, value))
