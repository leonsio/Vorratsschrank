"""GM865 UART receive mode for plain GTIN and GS1 with an optional terminator."""
from calendar import monthrange
from datetime import date
import logging
import re
import time

from store import valid_ean


GS1_PREFIXES = (']d2', ']C1', ']Q3')


def decode_scan(payload):
    if valid_ean(payload):
        return payload, None
    if payload[:3] in GS1_PREFIXES:
        fields = gs1_fields(payload[3:])
    elif payload.startswith('(01)'):
        fields = dict(re.findall(r'\((\d{2,4})\)([^()\x1d]+)', payload))
    else:
        return '', None
    code = fields.get('01', '')
    if len(code) != 14 or not valid_ean(code):
        return '', None
    raw_date = fields.get('15', '')
    if not re.fullmatch(r'[0-9]{6}', raw_date):
        return code, None
    year, month, day = (int(raw_date[i:i+2]) for i in (0, 2, 4))
    # Resolve the two-digit year in the GS1 window around the current year.
    current_year = date.today().year
    year = (current_year - 49) + ((year - (current_year - 49)) % 100)
    try:
        actual = date(year, month, day or monthrange(year, month)[1]).isoformat()
    except ValueError:
        actual = None
    return code, actual


def gs1_fields(payload):
    fields = {}
    sizes = {'01': 14, '11': 6, '12': 6, '13': 6, '15': 6, '16': 6, '17': 6, '20': 2}
    while payload:
        payload = payload.lstrip('\x1d')
        identifier, payload = payload[:2], payload[2:]
        if identifier in sizes:
            count = sizes[identifier]
            value, payload = payload[:count], payload[count:]
            if len(value) != count or not value.isascii() or not value.isdecimal():
                break
        elif identifier in ('10', '21', '22'):
            value, _, payload = payload.partition('\x1d')
        else:
            break
        fields[identifier] = value
    return fields


class Frames:
    def __init__(self):
        self.buffer = bytearray()
        self.started = None
        self.invalid = False

    def feed(self, data, now):
        frames = []
        for byte in data:
            if byte in (10, 13):
                if self.started is not None:
                    frames.append(self.finish())
            else:
                if self.started is None:
                    self.started = now
                if (32 <= byte <= 126 or byte == 29) and len(self.buffer) < 256:
                    self.buffer.append(byte)
                else:
                    self.invalid = True
        return frames

    def finish(self):
        frame = ('' if self.invalid else self.buffer.decode('ascii'), self.started)
        self.buffer.clear()
        self.started = None
        self.invalid = False
        return frame


ACK = bytes.fromhex('02 00 00 01 00 33 31')
WAKE = bytes.fromhex('7E 00 08 01 00 D9 00 DB 26')
TRIGGER = bytes.fromhex('7E 00 08 01 00 02 01 AB CD')
CANCEL = bytes.fromhex('7E 00 08 01 00 02 00 AB CD')


def strip_ack(buffer, data):
    buffer.extend(data)
    buffer[:] = buffer.replace(ACK, b'')
    for size in range(min(len(buffer), len(ACK) - 1), 0, -1):
        if buffer.endswith(ACK[:size]):
            data = bytes(buffer[:-size])
            del buffer[:-size]
            return data
    data = bytes(buffer)
    buffer.clear()
    return data


def uart_scanner(config, events, stop, active):
    import serial

    path = config.get('uart_port', '/dev/serial0')
    baud = int(config.get('uart_baudrate', 9600))
    gap = max(0, int(config.get('uart_gap_ms', 200))) / 1000
    while not stop.is_set():
        try:
            with serial.Serial(path, baudrate=baud, timeout=.05, write_timeout=.5, exclusive=True) as port:
                port.reset_input_buffer()
                events.put(('status', 'UART-Scanner bereit'))
                frame, last = Frames(), 0
                phase, deadline = 'idle', 0
                pending = bytearray()
                while not stop.is_set():
                    now = time.monotonic()
                    if not active.is_set():
                        if phase != 'idle':
                            port.write(CANCEL)
                            frame = Frames()
                            pending.clear()
                        phase = 'idle'
                    elif phase == 'idle':
                        port.reset_input_buffer()
                        pending.clear()
                        port.write(b'\x00')
                        phase, deadline = 'wake', now + .3
                    elif now >= deadline:
                        if phase == 'wake':
                            port.write(WAKE)
                            phase, deadline = 'trigger', now + .5
                        else:
                            port.write(TRIGGER)
                            phase, deadline = 'reading', now + 6
                    data = port.read(max(1, min(port.in_waiting, 256)))
                    if phase != 'reading':
                        continue
                    data = strip_ack(pending, data)
                    now = time.monotonic()
                    if gap and frame.started is not None and now-last >= gap:
                        events.put(('scan', frame.finish()))
                    if data:
                        last = now
                        for scan in frame.feed(data, now):
                            events.put(('scan', scan))
        except (OSError, ValueError):
            logging.exception('UART-Scanner nicht verfügbar: %s', path)
            events.put(('status', 'UART nicht verfügbar'))
            stop.wait(2)
