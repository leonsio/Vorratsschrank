from functools import lru_cache
from textwrap import wrap

from images import product_image, KWERY_LABELS, kwery_display
from PIL import Image, ImageDraw, ImageFont


BG = '#101b29'
CARD = '#203247'
MUTED = '#b4c8d8'
WHITE = '#f7fbff'
GREEN = '#167452'
RED = '#9c4936'
BLUE = '#295680'


@lru_cache(maxsize=24)
def font(size, bold=False):
    suffix = '-Bold' if bold else ''
    return ImageFont.truetype(f'/usr/share/fonts/truetype/dejavu/DejaVuSans{suffix}.ttf', size)


@lru_cache(maxsize=24)
def thumbnail(path, size, modified):
    with Image.open(path) as image:
        picture = image.convert('RGB')
        picture.thumbnail(size)
        return picture


class Screen:
    def __init__(self, app):
        self.app = app
        self.image = Image.new('RGB', (320, 480), BG)
        self.draw = ImageDraw.Draw(self.image)
        self.actions = []

    def text(self, x, y, text, size=18, color=WHITE, bold=False, width=290, anchor='lt'):
        text = str(text)
        face = font(size, bold)
        if self.draw.textlength(text, font=face) > width:
            while text and self.draw.textlength(text + '…', font=face) > width:
                text = text[:-1]
            text += '…'
        self.draw.text((x, y), text, font=face, fill=color, anchor=anchor)

    def center(self, y, text, **style):
        self.text(160, y, text, anchor='mt', **style)

    def box(self, bounds, color=CARD):
        self.draw.rounded_rectangle(bounds, radius=11, fill=color)

    def button(self, box, label, action, color=CARD, size=20):
        self.box(box, color)
        x, y, right, bottom = box
        self.text((x + right)//2, (y + bottom)//2, label, size, bold=True,
                  width=right-x-9, anchor='mm')
        self.actions.append((box, action))

    def header(self, title, subtitle=''):
        self.text(12, 15, title, 27, bold=True, width=296)
        if subtitle:
            self.text(12, 53, subtitle, 16, MUTED, width=296)

    def back(self, action):
        self.button((12, 424, 308, 472), 'Zurück', action)

    def pages(self, page, count, callback, y=368):
        if count < 2:
            return
        self.center(y+14, f'{page+1} / {count}', size=16, color=MUTED)
        if page:
            self.button((12, y, 100, y+46), '‹', lambda: callback(page-1))
        if page+1 < count:
            self.button((220, y, 308, y+46), '›', lambda: callback(page+1))

    def photo(self, ean, box, placeholder=True):
        x, y, right, bottom = box
        path = product_image(self.app.images.root, ean)
        try:
            picture = thumbnail(path, (right-x-6, bottom-y-6), path.stat().st_mtime_ns)
            self.box(box)
            self.image.paste(picture, ((x+right-picture.width)//2, (y+bottom-picture.height)//2))
        except OSError:
            if placeholder:
                self.box(box)
                self.text((x+right)//2, (y+bottom)//2, '—', 19, MUTED, anchor='mm')
            return False
        return True

    def home(self):
        app = self.app
        self.header('Vorrat')
        self.button((12, 59, 308, 156), 'Check-in', lambda: app.start_scan('in'), GREEN, 30)
        self.button((12, 164, 308, 261), 'Check-out', lambda: app.start_scan('out'), RED, 30)
        self.button((12, 269, 308, 366), 'Verwaltung', lambda: app.go('inventory'), BLUE, 27)
        self.button((12, 374, 308, 471), 'Einstellungen', lambda: app.go('settings'), size=27)

    def scan(self):
        app = self.app
        status = '' if app.status in ('UART-Scanner bereit', 'Scanner bereit') else app.status
        self.header('Check-in' if app.mode == 'in' else 'Check-out', status)
        self.button((12, 79, 308, 129), app.category_name(app.scan_category) + '  ›',
                    lambda: app.go('scan_categories'), BLUE, 19)
        if app.ean:
            product = app.store.product(app.ean)
            has_photo = self.photo(app.ean, (74, 146, 246, 297), placeholder=False)
            if app.scan_completed:
                x, y = (254, 269) if has_photo else (160, 225)
                self.draw.ellipse((x-28, y-28, x+28, y+28), fill=GREEN)
                self.draw.line([(x-13, y), (x-4, y+9), (x+14, y-10)], fill=WHITE, width=5, joint='curve')
            self.center(314, product['name'], size=20, bold=True)
            if app.scanned_date:
                self.center(344, f'MHD {app.format_date(app.scanned_date)}', size=16, color=MUTED)
        self.center(376 if app.ean else 232, app.message, size=20)
        self.back(app.end_scan)

    def inventory(self):
        app = self.app
        query = app.inventory_query.casefold()
        items = [
            item for item in app.store.inventory()
            if (app.filter_category is None or item['category_id'] == app.filter_category)
            and any(query in (item.get(field) or '').casefold() for field in ('name', 'brand', 'ean'))
        ]
        self.header('Bestand', f'{sum(i["quantity"] for i in items)} Stück')
        self.button((12, 75, 157, 122), app.category_name(app.filter_category),
                    lambda: app.go('filter_categories'), BLUE, 14)
        self.button((163, 75, 261 if query else 308, 122), app.inventory_query or 'Suchen',
                    app.search_inventory, size=16)
        if query:
            self.button((267, 75, 308, 122), '×', lambda: app.set_inventory_query(''), size=20)
        if not items:
            message = 'Keine passenden Produkte.' if query else 'Hier ist noch nichts eingelagert.'
            self.center(218, message, size=17, color=MUTED)
        page, pages, visible = app.paginate(items, 3)
        for index, item in enumerate(visible):
            y = 132 + index*77
            ean, category = item['ean'], item['category_id']
            self.box((12, y, 308, y+70))
            self.photo(ean, (16, y+7, 67, y+62))
            name = item['name']
            face = font(16, True)
            cut = len(name)
            while cut > 1 and self.draw.textlength(name[:cut], font=face) > 132:
                cut -= 1
            if cut < len(name) and ' ' in name[:cut]:
                cut = name.rfind(' ', 0, cut)
            self.text(73, y+7, name[:cut], 16, bold=True, width=132)
            self.text(73, y+26, name[cut:].lstrip(), 16, bold=True, width=132)
            self.text(73, y+49, f'{item["quantity"]}×', 15, bold=True, width=56)
            self.text(131, y+51, item['category'], 13, MUTED, width=73)
            self.actions.append(((12, y, 207, y+70), lambda e=ean, c=category: app.open_item(e, c)))
            self.button((210, y+9, 254, y+61), '−', lambda e=ean, c=category: app.store.change(e, 'out', c), RED, 23)
            self.button((260, y+9, 304, y+61), '+', lambda e=ean, c=category: app.store.change(e, 'in', c), GREEN, 23)
            app.queue_lookup(ean)
        self.pages(page, pages, app.set_page)
        self.back(lambda: app.go('home'))

    def detail(self):
        app = self.app
        ean, category = app.selected
        item = app.store.product(ean)
        self.header('Produkt', app.detail_lookup_message or app.category_name(category))
        self.photo(ean, (12, 75, 104, 164))
        name_lines = wrap(item['name'], 20, max_lines=2, placeholder='…')
        for index, line in enumerate(name_lines):
            self.text(114, 81+24*index, line, 19, bold=True, width=194)
        self.text(114, 135, ean, 16, MUTED, width=194)
        lines = []
        for key, label in (('brand', 'Marke'), ('package_size', 'Packung'), ('nutriscore', 'Nutri-Score'),
                           ('product_categories', 'Produktgruppen'), ('ingredients', 'Zutaten'),
                           ('source', 'Quelle')):
            if item.get(key):
                lines.extend(wrap(f'{label} · {item[key]}', 34))
        for key, label in KWERY_LABELS:
            if key in item and item[key] is not None:
                lines.extend(wrap(f'{label} · {kwery_display(item[key])}', 34))
        if not lines:
            lines = ['Produktdaten werden gesucht …' if ean in app.pending else 'Keine weiteren Produktdaten']
        page, pages, visible = app.paginate(lines, 4)
        for index, line in enumerate(visible):
            self.text(13, 174+23*index, line, 15, MUTED, width=295)
        self.pages(page, pages, app.set_page, 265)
        self.button((12, 317, 155, 364), 'Name', app.edit_name, BLUE, 18)
        self.button((164, 317, 308, 364), 'MHD', lambda: app.go('lots'), BLUE, 18)
        self.button((12, 372, 155, 416), 'Daten aktualisieren', app.refresh_selected, BLUE, 13)
        self.button((164, 372, 308, 416), 'Bestand löschen', app.confirm_item, RED, 14)
        self.back(app.return_inventory)

    def lots(self):
        app = self.app
        ean, category = app.selected
        product = app.store.product(ean)
        days = product.get('shelf_life_days')
        self.header('Haltbarkeit', product['name'])
        self.button((12, 77, 308, 125), f'Typisch: {days} Tage' if days else 'Typische Haltbarkeit',
                    app.edit_shelf_life, BLUE, 18)
        lots = app.store.lots(ean, category)
        page, pages, visible = app.paginate(lots, 4)
        for index, lot in enumerate(visible):
            y = 134 + index*57
            value = lot['best_before']
            label = app.format_date(value) if value else 'Ohne MHD'
            self.button((12, y, 308, y+49), f'{label}  ·  {lot["quantity"]} Stück',
                        lambda old=value: app.edit_date(old), size=18)
        self.pages(page, pages, app.set_page)
        self.back(lambda: app.go('detail'))

    def categories(self, purpose):
        app = self.app
        title = {'scan_categories': 'Scan-Kategorie', 'filter_categories': 'Bestand filtern',
                 'categories': 'Kategorien', 'default_categories': 'Standardkategorie'}[purpose]
        self.header(title)
        categories = app.store.categories()
        if purpose == 'filter_categories':
            categories.insert(0, {'id': None, 'name': 'Alle Kategorien'})
        if purpose == 'categories':
            categories = categories[1:]
            self.button((12, 63, 308, 111), '+ Neue Kategorie', lambda: app.edit_category(None), GREEN)
        if not categories:
            self.center(218, 'Noch keine eigenen Kategorien', size=17, color=MUTED)
        default = app.store.default_category() if purpose == 'default_categories' else None
        page, pages, visible = app.paginate(categories, 4)
        for index, category in enumerate(visible):
            y = 125 + index*58
            selected = default is not None and category['id'] == default
            label = '✓  ' + category['name'] if selected else category['name']
            self.button((12, y, 308, y+50), label,
                        lambda c=category: app.select_category(purpose, c), BLUE if selected else CARD, size=19)
        self.pages(page, pages, app.set_page)
        target = {'scan_categories': 'scan', 'filter_categories': 'inventory', 'categories': 'settings',
                  'default_categories': 'settings'}[purpose]
        self.back(lambda: app.go(target))

    def category(self):
        app = self.app
        self.header('Kategorie', app.category_name(app.selected_category))
        self.button((12, 124, 308, 191), 'Umbenennen', lambda: app.edit_category(app.selected_category), BLUE)
        self.button((12, 211, 308, 278), 'Kategorie löschen', app.confirm_category, RED)
        self.back(lambda: app.go('categories'))

    def settings(self):
        app = self.app
        self.header('Einstellungen')
        self.button((12, 61, 308, 109), 'Kategorien verwalten', lambda: app.go('categories'), BLUE, 18)
        self.button((12, 117, 308, 165), 'Standard: ' + app.category_name(app.store.default_category()),
                    lambda: app.go('default_categories'), BLUE, 17)
        self.button((12, 173, 308, 221), f'Scanner-Timeout · {app.scan_timeout} s',
                    lambda: app.edit_timeout('scan_timeout', 'Scanner-Timeout'), size=17)
        self.button((12, 229, 308, 277), f'Display-Timeout · {app.display_timeout} s',
                    lambda: app.edit_timeout('display_timeout', 'Display-Timeout'), size=17)
        self.button((12, 294, 308, 346), 'Indizierung starten', app.start_indexing, BLUE, 19)
        remaining = len(app.index_queue) + (app.indexing_product is not None)
        if remaining:
            self.center(363, f'Indizierung: {app.index_total - remaining} / {app.index_total}', size=16, color=MUTED)
        elif app.index_total:
            self.center(363, f'{app.index_total} Produkte geprüft', size=16, color=MUTED)
        elif app.index_total == 0:
            self.center(363, 'Keine Produkte zum Prüfen', size=16, color=MUTED)
        self.back(lambda: app.go('home'))

    def confirm(self):
        app = self.app
        title, message, _, cancel = app.dialog
        self.header(title)
        for index, line in enumerate(wrap(message, 26)):
            self.center(137+28*index, line, size=18)
        self.button((12, 333, 308, 393), 'Löschen', app.accept_confirmation, RED)
        self.back(cancel)

    def editor(self):
        app = self.app
        self.header(app.editor_title, app.editor_hint)
        self.box((12, 82, 308, 137))
        self.text(22, 99, app.editor_display(), 22, width=276)
        if app.editor_error:
            self.text(12, 149, app.editor_error, 15, '#ffb398')
        if app.editor_kind == 'text':
            rows = ['QWERTZUIOP', 'ASDFGHJKL', 'YXCVBNM']
            if app.shift:
                rows = ['ÄÖÜ0123456', '789-_/.,:', 'ß+&()!?']
            for index, row in enumerate(rows):
                x = (320-len(row)*30)//2
                for char in row:
                    y = 176 + index*52
                    value = char.lower() if app.editor_value and not app.shift else char
                    self.button((x, y, x+28, y+47), value, lambda v=value: app.type_char(v), size=16)
                    x += 30
            self.button((12, 332, 80, 393), 'Ä/123' if not app.shift else 'ABC', app.toggle_shift, size=15)
            self.button((86, 332, 227, 393), 'Leerzeichen', lambda: app.type_char(' '), size=15)
            self.button((233, 332, 308, 393), '⌫', app.backspace, size=20)
        else:
            for index, key in enumerate('123456789×0⌫'):
                x = 12 + index%3*100
                y = 175 + index//3*60
                action = {'×': app.clear_input, '⌫': app.backspace}.get(key, lambda k=key: app.type_char(k))
                self.button((x, y, x+96, y+52), key, action, size=23)
        self.button((12, 424, 154, 472), 'Abbrechen', app.editor_cancel, size=17)
        self.button((164, 424, 308, 472), app.editor_save_label, app.save_editor, GREEN, 17)

    def render(self):
        if self.app.screen in ('scan_categories', 'filter_categories', 'categories', 'default_categories'):
            self.categories(self.app.screen)
        else:
            getattr(self, self.app.screen)()
        return self.image
