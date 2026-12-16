#!/usr/bin/env python3
"""aio_fw.py — прошивка LCD Lian Li HydroShift (0416:7398) из Linux.

Точный порт протокола родного L-Connect 3 v2.2.1 (декомпиляция в
research_clients/, сводка в КЛИЕНТ_LCD_реверс.md):

  1. загрузка:  B-канал (report 0x02) cmd 0x0B, чанки по 1013 байт:
     [02][0B][total u32be][num u24be][len u16be][chunk][нулевая набивка до 1024]
     после каждого чанка — чтение входного отчёта (ACK), пауза 10 мс;
     устройство накапливает данные в RAM-буфере 0x80FB8780, в конце
     проверяет магию 78 56 34 12 55 AA AA 55 по смещению 0x80000
     (обр. 0x814DC) и пишет файл c:\\K_DOWNLOAD\\HydroShift.bin с проверкой;
  2. активация: B cmd 0x0A, payload [0x01]; прошивка читает u32@0x6000
     файла, проверяет магию по этому смещению, копирует файл в
     c:\\HydroShift.bin, сверяет копию байт-в-байт и уходит в перезагрузку
     (обр. 0x8101C, код ошибки ответа: 0=ок, 1=нет загрузки, 3=магия,
     0xB=копия не совпала);
  3. ожидание возврата устройства на шину (перезагрузка MCU, окно
     загрузчика 0416:3F0B ~2 c), затем handshake + версия прошивки.

Криптографической подписи в протоколе НЕТ: только магия в заголовке и
сверка копии файла. Официальные .bin с CDN Lian Li подходят как есть
(проверено: u32@0x6000=0x80000, магия@0x80000 у всех четырёх образов).

СЕКЬЮРИТИ:
  - реальная прошивка требует явного флага --yes;
  - перед прошивкой остановить всё, что шлёт на экран (aio-lcd-monitor),
    и не трогать устройство до конца цикла;
  - во время активации помпа останавливается на время перезагрузки MCU
    (~2-5 c, как при уже используемом сбросе 0x8E).

Примеры:
  python3 aio_fw.py verify fw7398.bin          # офлайн-проверка образа
  python3 aio_fw.py status                     # handshake + версия
  python3 aio_fw.py flash fw.bin --yes
"""

import argparse
import sys
import time

try:
    import hid
except ImportError:  # verify работает и без hidapi
    hid = None

VID, PID = 0x0416, 0x7398

A_SIZE, A_HDR = 64, 6
B_SIZE, B_HDR = 1024, 11
B_MAX = B_SIZE - B_HDR                 # 1013 байт полезной нагрузки чанка
IN_SIZE = 512                          # официальный клиент читает 512-байт отчёты

CMD_ACTIVE_FIRMWARE = 0x0A             # B-канал: активировать загруженную прошивку
CMD_UPLOAD_FIRMWARE = 0x0B             # B-канал: данные прошивки чанками
HANDSHAKE, GET_FIRMWARE = 0x81, 0x86   # A-канал

FW_MAGIC = bytes.fromhex("7856341255AAA A55".replace(" ", ""))
FW_MAGIC_OFF = 0x80000                 # где магию ищет прошивка (lit 0x81874)

DISCARD_PACKETS = 10                   # discardInputPacket(10)
PACKET_PAUSE_MS = 10                   # Thread.Sleep(10) между чанками
READ_TIMEOUT_MS = 10_000               # WriteTimeout = ReadTimeout = 10 c
PRE_ACTIVATE_PAUSE_S = 2.0             # Thread.Sleep(2000) после загрузки
POST_ACTIVATE_PAUSE_S = 5.0            # Thread.Sleep(5000) после активации
REBOOT_WATCH_S = 40.0                  # сколько ждать возврата устройства


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------- образ .bin

def verify_image(path):
    """Офлайн-проверка образа прошивки: то, что проверяет само устройство."""
    with open(path, "rb") as f:
        data = f.read()
    errors = []
    if len(data) < FW_MAGIC_OFF + 8:
        errors.append(f"файл короткий: {len(data)} байт (нужно >= {FW_MAGIC_OFF + 8})")
        return errors, data
    if len(data) >= 0x6004:
        ptr = int.from_bytes(data[0x6000:0x6004], "little")
        if ptr != FW_MAGIC_OFF:
            errors.append(f"u32@0x6000 = {ptr:#x}, ожидалось {FW_MAGIC_OFF:#x}")
        else:
            log(f"указатель образа @0x6000 = {ptr:#x} — ок")
    if data[FW_MAGIC_OFF:FW_MAGIC_OFF + 8] != FW_MAGIC:
        errors.append(f"магии {FW_MAGIC.hex()} нет по смещению {FW_MAGIC_OFF:#x}")
    else:
        log(f"магия {FW_MAGIC.hex()} @ {FW_MAGIC_OFF:#x} — ок")
        # заголовок: магия (8) + дата сборки (11) + время (9) + нули + версия
        date = data[FW_MAGIC_OFF + 8:FW_MAGIC_OFF + 8 + 11]
        ver = data[FW_MAGIC_OFF + 8 + 11:].split(b"\0")
        ver = next((v for v in ver[1:] if v.startswith(b"N9")), ver[0])
        log(f"сборка: {date.decode('ascii', 'replace')} {ver.decode('ascii', 'replace')}")
    return errors, data


# ---------------------------------------------------------------- транспорт

def a_packet(cmd, payload=b""):
    pkt = bytearray(A_SIZE)
    pkt[0], pkt[1] = 0x01, cmd
    pkt[5] = len(payload)
    pkt[A_HDR:A_HDR + len(payload)] = payload
    return bytes(pkt)


def b_packet(cmd, total, num, chunk):
    pkt = bytearray(B_SIZE)
    pkt[0], pkt[1] = 0x02, cmd
    pkt[2:6] = total.to_bytes(4, "big")
    pkt[6:9] = num.to_bytes(3, "big")
    pkt[9:11] = len(chunk).to_bytes(2, "big")
    pkt[B_HDR:B_HDR + len(chunk)] = chunk
    return bytes(pkt)


def parse_b(data):
    """Ответ устройства на B-команду: (cmd, len, payload)."""
    if len(data) < B_HDR or data[0] != 0x02:
        return None, 0, b""
    n = (data[9] << 8) | data[10]
    return data[1], n, bytes(data[B_HDR:B_HDR + n])


class FWSession:
    def __init__(self):
        path = None
        for d in hid.enumerate(VID, PID):
            path = d["path"]
            break
        if path is None:
            raise RuntimeError("устройство 0416:7398 не найдено на шине")
        self.h = hid.Device(path=path)

    def close(self):
        try:
            self.h.close()
        except Exception:
            pass

    def read(self, timeout_ms):
        raw = self.h.read(IN_SIZE, timeout=max(0, int(timeout_ms)))
        return bytes(raw) if raw else b""

    def write(self, pkt):
        n = self.h.write(pkt)
        if n <= 0:
            raise RuntimeError(f"hid write вернул {n}")

    def a_command(self, cmd, timeout_ms=3000):
        self.write(a_packet(cmd))
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            r = self.read(min(100, int((deadline - time.monotonic()) * 1000)))
            if len(r) >= A_HDR and r[0] == 0x01 and r[1] == cmd:
                return r
        return b""

    def discard_input(self, times=DISCARD_PACKETS):
        """Сброс застрявших входных отчётов (discardInputPacket, 50 мс на чтение)."""
        for i in range(times):
            r = self.read(50)
            if not r:
                break
            log(f"— сброшен входной пакет {i + 1}: {r[:11].hex(' ')}")

    def info(self):
        r = self.a_command(HANDSHAKE)
        if r:
            d = r[A_HDR:A_HDR + r[5]]
            pump = int.from_bytes(d[2:4], "big") if len(d) >= 4 else 0
            log(f"handshake: помпа {pump} rpm")
        else:
            log("handshake: нет ответа")
        self.write(a_packet(GET_FIRMWARE))
        ver = []
        for _ in range(2):
            r = self.read(1000)
            if len(r) >= A_HDR and r[1] == GET_FIRMWARE:
                ver.append(r[A_HDR:A_HDR + r[5]].split(b"\0")[0].decode("utf-8", "replace"))
        if ver:
            log(f"прошивка: {' | '.join(ver)}")
        return ver


# ---------------------------------------------------------------- обновление

def upload_firmware(s, data):
    """B cmd 0x0B чанками по 1013 байт + чтение ACK после каждого."""
    total = len(data)
    n_chunks = (total + B_MAX - 1) // B_MAX
    log(f"загрузка: {total} байт, {n_chunks} пакетов")
    t0 = time.monotonic()
    for i, off in enumerate(range(0, total, B_MAX)):
        chunk = data[off:off + B_MAX]
        s.write(b_packet(CMD_UPLOAD_FIRMWARE, total, i, chunk))
        r = s.read(READ_TIMEOUT_MS)
        if not r:
            raise RuntimeError(f"нет ACK на пакет {i + 1}/{n_chunks}")
        if (i + 1) % 100 == 0 or i + 1 == n_chunks:
            dt = time.monotonic() - t0
            log(f"… {i + 1}/{n_chunks} пакетов, {dt:.1f} с ({(i + 1) / dt:.0f} п/с)")
        time.sleep(PACKET_PAUSE_MS / 1000)


def active_firmware(s):
    """B cmd 0x0A payload [0x01]: устройство проверяет, копирует и уходит в ребут."""
    payload = b"\x01"
    s.write(b_packet(CMD_ACTIVE_FIRMWARE, len(payload), 0, payload))
    deadline = time.monotonic() + READ_TIMEOUT_MS / 1000
    while time.monotonic() < deadline:
        r = s.read(min(100, int((deadline - time.monotonic()) * 1000)))
        if len(r) >= B_HDR and r[0] == 0x02 and r[1] == CMD_ACTIVE_FIRMWARE:
            _, n, d = parse_b(r)
            log(f"ответ активации: payload={d[:4].hex(' ') if d else '(пусто)'} "
                f"(0=ок; 1=нет загрузки, 3=магия, B=копия не совпала — коды в байте после cmd)")
            return True
    return False


def wait_reboot(s, watch_s=REBOOT_WATCH_S):
    """Ждать перезагрузку MCU: устройство уходит с шины и возвращается."""
    log("жду перезагрузку устройства…")
    gone = False
    deadline = time.monotonic() + watch_s
    while time.monotonic() < deadline:
        if not gone:
            if not hid.enumerate(VID, PID):
                gone = True
                log("устройство ушло с шины (перезагрузка)…")
        elif hid.enumerate(VID, PID):
            log("устройство вернулось на шину")
            return True
        time.sleep(0.3)
    return gone


def do_flash(path):
    errors, data = verify_image(path)
    if errors:
        for e in errors:
            log(f"ОБРАЗ НЕ ГОДЕН: {e}")
        sys.exit(1)

    log("=== останавливать LCD-службы и не трогать устройство до конца цикла ===")
    s = FWSession()
    try:
        s.info()
        s.discard_input()
        upload_firmware(s, data)
        time.sleep(PRE_ACTIVATE_PAUSE_S)
        if not active_firmware(s):
            log("ОШИБКА: нет ответа на активацию — устройство не перезагрузится, "
                "загрузка осталась в RAM и потеряется при ребуте. Не шить повторно "
                "без раздумий; сначала status.")
            sys.exit(2)
        time.sleep(POST_ACTIVATE_PAUSE_S)
        if wait_reboot(s):
            time.sleep(3.0)
            s.close()
            time.sleep(2.0)
            s = FWSession()
            s.info()
            log("=== готово: прошивка применена, помпа снова на связи ===")
        else:
            log("устройство не перезагрузилось — активация не принята")
            sys.exit(3)
    finally:
        s.close()


def main():
    ap = argparse.ArgumentParser(description="Прошивка HydroShift LCD (0416:7398)")
    ap.add_argument("action", choices=["verify", "status", "flash"])
    ap.add_argument("image", nargs="?")
    ap.add_argument("--yes", action="store_true", help="подтверждение записи прошивки")
    args = ap.parse_args()

    if args.action == "verify":
        if not args.image:
            ap.error("нужен путь к .bin")
        errors, _ = verify_image(args.image)
        if errors:
            sys.exit(1)
        log("образ годен для прошивки (проверки устройства воспроизведены)")
    elif args.action == "status":
        if hid is None:
            log("hid module missing — pip install hid (hidapi)")
            sys.exit(5)
        s = FWSession()
        try:
            s.info()
        finally:
            s.close()
    elif args.action == "flash":
        if not args.image:
            ap.error("нужен путь к .bin")
        if not args.yes:
            log("ЗАПИСЬ В УСТРОЙСТВО. Это перепрошьёт MCU экрана/помпы; откат — "
                "официальный .bin той же командой. Для подтверждения добавь --yes.")
            sys.exit(4)
        if hid is None:
            log("hid module missing — pip install hid (hidapi)")
            sys.exit(5)
        do_flash(args.image)


if __name__ == "__main__":
    main()
