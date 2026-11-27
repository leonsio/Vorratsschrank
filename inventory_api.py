"""Inventory edits executed on the app's SQLite-owning thread."""

from datetime import date

from uart import decode_scan


def apply_inventory_action(store, lookup, data):
    action = data.get('action')
    raw = data.get('code')
    if not isinstance(raw, str) or len(raw) > 256:
        raise ValueError('Ungültiger Barcode')
    code, scanned_date = decode_scan(raw.strip())
    if not code:
        raise ValueError('Ungültiger Barcode oder ungültige Prüfziffer')
    ean = store.barcode_key(code)
    category = data.get('category_id', store.default_category())
    if type(category) is not int or category not in {c['id'] for c in store.categories()}:
        raise ValueError('Kategorie existiert nicht')

    def parse_date(key, default=None):
        value = data.get(key, default)
        if value is not None and (not isinstance(value, str) or len(value) != 10):
            raise ValueError('Datum als JJJJ-MM-TT eingeben')
        return date.fromisoformat(value).isoformat() if value is not None else None

    if action == 'identify':
        return {'product': store.product(ean), 'best_before': scanned_date}
    if action in ('in', 'out'):
        best_before = parse_date('best_before', scanned_date)
        quantity, changed = store.change(ean, action, category, best_before)
        if not changed:
            raise ValueError('Kein passender Bestand in dieser Kategorie')
        if action == 'in':
            lookup(ean, scanned=True)
        return {'ean': ean, 'quantity': quantity}
    if not store.lots(ean, category):
        raise ValueError('Produkt ist hier nicht im Bestand')
    if action == 'refresh':
        return {'ean': ean, 'queued': lookup(ean, manual=True)}
    if action == 'move':
        target = data.get('target_category_id')
        if type(target) is not int or target not in {c['id'] for c in store.categories()}:
            raise ValueError('Zielkategorie existiert nicht')
        store.move(ean, category, target)
    elif action == 'rename':
        name = data.get('name')
        if not isinstance(name, str) or len(name.strip()) > 120:
            raise ValueError('Produktname ist ungültig')
        store.edit_product(ean, 'custom_name', name.strip() or None)
    elif action == 'date':
        store.set_best_before(ean, category, parse_date('old'), parse_date('best_before'))
    elif action == 'delete':
        store.delete(ean, category)
    else:
        raise ValueError('Unbekannte Aktion')
    return {'ean': ean}
