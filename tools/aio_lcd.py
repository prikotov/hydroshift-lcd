#!/usr/bin/env python3
"""
aio_lcd.py — control tool for the Lian Li HydroShift LCD screen (USB 0416:7398).

Написан по образцу lian-li-linux (sgtaziz/lian-li-linux, commit 09b7ffe,
crates/lianli-devices/src/hydroshift_lcd/): те же пакеты, паузы и порядок команд.

Транспорт — HID:
  A-канал: output report 0x01, 64 байта: [0]=1 [1]=cmd [5]=len [6..]=data
    0x81 handshake -> fan_rpm u16BE, pump_rpm u16BE, temp_valid, temp_int, temp_frac
    0x86 прошивка  -> версия, следом второй ответ с датой
    0x8E сброс     -> на один запрос два отчёта подряд: payload[0] 2, затем 1 = успех
  B-канал: output report 0x02, 1024 байта, данные чанками по 1013:
    [0]=2 [1]=cmd [2..6]=total u32BE [6..9]=номер_чанка u24BE [9..11]=len u16BE [11..]=data
    0x0C LCD control: [mode, яркость, поворот, 0, 0, 0, 0, fps]
         mode 1 = Application (кадры с хоста), 4 = LcdSetting (яркость и поворот)
    0x0D access unit H.264, 0x0E JPEG целиком, 0x17 «экран доступен»
  Ответы устройство шлёт теми же каналами. Фоновый читатель запрашивает
  handshake раз в секунду, поэтому ждём отчёт с нужным cmd, остальные
  перескакиваем.

Порядок работы (initialize_device / reset_device / check_and_recover_lcd):
  сброс 0x8E -> тишина (на случай перезапуска устройства через загрузчик)
  -> пауза 10 с -> прошивка -> handshake -> фоновый читатель -> 2 с
  -> LCD control mode=1.
  Brightness management (mode=4 LcdSetting packet) intentionally removed:
  the panel keeps its own brightness; this tool does not set or store it.
  Оговорка: подтверждённый сброс устройство видимо НЕ перезапускает — помпа,
  USB-номер и ответ 0x17 не меняются (зонд 13.12). Настоящий перезапуск
  виден в журнале ядра (usb 1-9: disconnect -> nuvoTon -> HydroShift).

Usage:
  python3 aio_lcd.py <command>
    info                          помпа, жидкость, прошивка
    reset                         сброс и пауза, пока устройство перезапустится
    static <картинка>             чистый старт (сброс + init) и одна картинка
    stream [fps]                  чистый старт и живой поток H.264 с мониторингом
    jpeg <картинка>               то же, что static, но по умолчанию без сброса
    monitor [интервал_с]          служба: картинка мониторинга кадром JPEG раз в интервал
    monitor h264 [fps]            служба: живой поток H.264
  Ключи: --no-reset, --hold С (сколько показывать),
         --dry-run (stream без устройства).
"""
import argparse
import io
import os
import signal
import subprocess
import sys
import threading
import time
from collections import Counter, deque

import hid

VID, PID = 0x0416, 0x7398
WIDTH = HEIGHT = 480

A_SIZE, A_HDR = 64, 6                 # A-канал, report 0x01
B_SIZE, B_HDR = 1024, 11              # B-канал, report 0x02
B_MAX = B_SIZE - B_HDR                # 1013 байт данных в чанке
IN_SIZE = 1024                        # буфер под входной отчёт
MAX_FRAME = 153_600                   # предел размера кадра для устройства
MAX_AU = 4 * 1024 * 1024              # access unit больше этого = поток без границ

HANDSHAKE, GET_FIRMWARE, RESET_DEVICE = 0x81, 0x86, 0x8E                  # A-канал
LCD_CONTROL, SEND_H264, SEND_JPEG, LCD_AVAILABLE = 0x0C, 0x0D, 0x0E, 0x17  # B-канал
MODE_APPLICATION = 1   # MODE_SETTING (4, LcdSetting) удалён — яркостью не управляем

MAX_FPS = 24                          # AIO_LCD_480.max_fps
ACK_MS = 20                           # read_ack после кадра (ACK_TIMEOUT_MS)
CONTROL_ACK_MS = 1000                 # read_ack после LCD control (READ_TIMEOUT_MS)
INIT_SETTLE_S, INIT_PAUSE_S = 10.0, 2.0
# После сброса устройство может перезапуститься через загрузчик — уйти с шины
# на 5–8 с, наблюдали и дважды подряд с задержкой ~12 с (журнал ядра 13.12).
# Поэтому сброс завершён только после тишины: не меньше WATCH секунд и не раньше
# чем QUIET секунд после последнего возвращения на шину.
RESET_WATCH_S, RESET_QUIET_S = 40.0, 15.0

# Content rotation for the pump mounting orientation (found empirically):
# 0 -> sideways, 90 (CCW) -> upside down, 270 (CW, i.e. 90 degrees) -> correct.
LCD_ROTATION = 270


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def parse_handshake(report):
    """try_parse_handshake: fan_rpm, pump_rpm, temp_valid, температура жидкости."""
    data = report[A_HDR:A_HDR + report[5]]
    if len(data) < 4:
        raise RuntimeError(f"handshake: короткий ответ ({len(data)} Б)")
    temp = data[5] + (data[6] % 10) / 10 if len(data) >= 7 else None
    return (int.from_bytes(data[0:2], "big"), int.from_bytes(data[2:4], "big"),
            len(data) >= 5 and data[4] != 0, temp)


def firmware_text(report):
    data = report[A_HDR:A_HDR + report[5]]
    return data.split(b"\0")[0].decode("utf-8", "replace")


def b_packet(cmd, total, num, chunk):
    """build_lcd_packet: один B-пакет на 1024 байта."""
    pkt = bytearray(B_SIZE)
    pkt[0], pkt[1] = 0x02, cmd
    pkt[2:6] = total.to_bytes(4, "big")
    pkt[6:9] = num.to_bytes(3, "big")
    pkt[9:11] = len(chunk).to_bytes(2, "big")
    pkt[B_HDR:B_HDR + len(chunk)] = chunk
    return bytes(pkt)


def find_au_split(data):
    """Граница следующего access unit (controller.rs find_au_split): старт-код
    AUD (9), а если AUD в потоке нет — среза (1/5)."""
    on_aud, seen, i = None, False, 0
    while i + 3 < len(data):
        at = i
        if data[i:i + 4] == b"\x00\x00\x00\x01":
            if i + 4 >= len(data):
                break
            nal, step = data[i + 4] & 0x1F, 5
        elif data[i:i + 3] == b"\x00\x00\x01":
            nal, step = data[i + 3] & 0x1F, 4
        else:
            i += 1
            continue
        i = at + step
        if on_aud is None and nal in (1, 5, 9):
            on_aud = nal == 9
        boundary = on_aud is not None and (nal == 9 if on_aud else nal in (1, 5))
        if boundary:
            if seen:
                return at
            seen = True
    return None


def encoder_cmd(fps):
    """encoder_codec_args_live (Libx264): сырые RGBA-кадры -> Annex-B H.264.
    AIO_NVENC=1 — кодировать на GPU (h264_nvenc): CPU почти свободен.
    GOP в обоих случаях НЕ задаём (дефолт ≈ IDR раз в ~10 с — проверенный
    каденс; частые IDR замораживают дисплей платы — HISTORY 17.12)."""
    common = [
        "ffmpeg", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{WIDTH}x{HEIGHT}",
        "-r", str(fps), "-i", "pipe:0",
        "-r", str(fps),
    ]
    if os.environ.get("AIO_NVENC") == "1":
        codec = [
            "-c:v", "h264_nvenc", "-preset", "p1", "-tune", "ll",
            "-profile:v", "baseline", "-bf", "0", "-delay", "0",
            "-pix_fmt", "yuv420p", "-color_range", "pc",
        ]
    else:
        params = "slices=1"
        if os.environ.get("AIO_KEYINT") == "1":
            # "base frame only" scheme: every frame is a standalone
            # IDR (ничего не зависит от прошлых кадров). ВНИМАНИЕ: IDR раз в 2 с
            # в сплошном потоке с дельтами замораживал дисплей — проверено фото;
            # в режиме «один кадр раз в 2 с» не проверено — тестировать с фото!
            params = "slices=1:keyint=1"
        codec = [
            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
            "-threads", "1", "-x264-params", params, "-pix_fmt", "yuv420p", "-color_range", "pc",
        ]
    return common + codec + ["-an", "-f", "h264", "pipe:1"]


class AioLCD:
    """Владелец устройства: фоновый читатель, все команды под одним замком."""

    def __init__(self, fps=MAX_FPS):
        self.h = hid.Device(vid=VID, pid=PID)
        self.rotation = 0
        self.fps = fps
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._reader = None
        self._handshake = None            # (fan, pump, valid, temp, когда получен)
        self._handshake_due = 0.0
        self.rx = deque(maxlen=4000)      # входные отчёты: (t, cmd, длина, начало)
        self.ops = deque(maxlen=16)       # команды B-канала: (t, cmd, чанков, байт, ждущий ответ)
        self.frames = {"n": 0, "bytes": 0, "max": 0, "since": None}

    def close(self):
        self._stop.set()
        if self._reader:
            self._reader.join(timeout=2)
        with self._lock:
            self.h.close()

    # --- транспорт ---
    def _write_a(self, cmd):
        pkt = bytearray(A_SIZE)
        pkt[0], pkt[1] = 0x01, cmd
        self.h.write(bytes(pkt))

    def _read(self, timeout_ms):
        """Один входной отчёт (b"" — по таймауту). Вызывать под замком."""
        return bytes(self.h.read(IN_SIZE, timeout=max(0, int(timeout_ms))))

    def _take(self, r):
        if len(r) < 2:
            return
        self.rx.append((time.monotonic(), r[1], len(r), bytes(r[:16])))
        if r[1] == HANDSHAKE:
            try:
                self._handshake = (*parse_handshake(r), time.monotonic())
            except RuntimeError:
                pass

    def _wait_report(self, cmd, timeout_ms):
        """Ждать отчёт с нужным cmd, перескакивая чужие (send_a_command)."""
        deadline = time.monotonic() + timeout_ms / 1000
        for _ in range(64):
            left = deadline - time.monotonic()
            if left <= 0:
                break
            r = self._read(min(100, left * 1000))
            if r:
                self._take(r)
                if r[1] == cmd:
                    return r
        raise TimeoutError(f"0x{cmd:02x}: нет ответа за {timeout_ms} мс")

    def read_ack(self, timeout_ms):
        """read_ack: первый отчёт, не являющийся handshake (None — не дождались)."""
        deadline = time.monotonic() + timeout_ms / 1000
        for _ in range(16):
            left = deadline - time.monotonic()
            if left <= 0:
                break
            r = self._read(min(100, left * 1000))
            if r:
                self._take(r)
                if r[1] != HANDSHAKE:
                    return r
        return None

    def a_command(self, cmd, timeout_ms=3000):
        with self._lock:
            self._write_a(cmd)
            return self._wait_report(cmd, timeout_ms)

    def send_b(self, cmd, data, ack_ms=ACK_MS):
        """Данные чанками по 1013 байт подряд, затем read_ack."""
        chunks = [data[off:off + B_MAX] for off in range(0, len(data), B_MAX)] or [b""]
        t = time.monotonic()
        with self._lock:
            for num, chunk in enumerate(chunks):
                pkt = b_packet(cmd, len(data), num, chunk)
                n = self.h.write(pkt)
                if not n or n <= 0:
                    # молча потерянный чанк = потерянный кадр без следа (видели
                    # skipped frames observed on a unit, 2026-12-17) — make it loud
                    raise RuntimeError(f"HID write вернул {n} (cmd 0x{cmd:02X} чанк {num})")
            reply = self.read_ack(ack_ms)
        if cmd != SEND_H264 and cmd != SEND_JPEG:       # кадры считаются в frames
            self.ops.append((t, cmd, len(chunks), len(data), reply is not None))
        return reply

    def drain(self):
        """Вычитать отчёты, висящие в очереди с прошлого сеанса."""
        stale = []
        with self._lock:
            for _ in range(16):
                r = self._read(0)
                if not r:
                    break
                self._take(r)
                stale.append(r)
        return stale

    # --- фоновый читатель ---
    def start_reader(self):
        """background_reader: handshake раз в секунду + непрерывное чтение по 20 мс."""
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self):
        while not self._stop.is_set():
            try:
                with self._lock:
                    now = time.monotonic()
                    if now >= self._handshake_due:
                        self._write_a(HANDSHAKE)
                        self._handshake_due = now + 1.0
                    r = self._read(20)
                    if r:
                        self._take(r)
            except Exception as e:
                log(f"фоновый читатель остановлен: {e}")
                return
            self._stop.wait(0.1)

    # --- A-канал ---
    def handshake(self, max_age=2.0):
        """(fan_rpm, pump_rpm, temp_valid, temp). Свежий ответ читателя — без запроса."""
        hs = self._handshake
        if hs and time.monotonic() - hs[4] < max_age:
            return hs[:4]
        return parse_handshake(self.a_command(HANDSHAKE))

    def firmware(self):
        version = firmware_text(self.a_command(GET_FIRMWARE, 3000))
        with self._lock:
            try:
                self._wait_report(GET_FIRMWARE, 1000)      # дата прошивки — следом
            except TimeoutError:
                pass
        return version

    def reset(self):
        """reset_device: 0x8E без данных, успех = payload[0] == 1. Устройство
        отвечает двумя отчётами подряд — 2 и следом 1 (проверено на живом 13.12),
        поэтому один запрос читаем до единицы и дочитываем хвост. Если после
        ответа тишина больше секунды — запрос повторяем (всего три попытки):
        сервис стартует без присмотра и не должен умереть из-за одного сброса."""
        with self._lock:
            for _ in range(3):
                self._write_a(RESET_DEVICE)
                while True:
                    try:
                        r = self._wait_report(RESET_DEVICE, 1000)
                    except TimeoutError:
                        break
                    code = r[A_HDR]
                    log(f"сброс: ответ {code}" + (" — устройство сброшено" if code == 1 else ""))
                    if code == 1:
                        self._reset_tail()
                        return True
            log("сброс: ответа нет")
            return False

    def _reset_tail(self):
        with self._lock:
            try:
                while True:
                    r = self._wait_report(RESET_DEVICE, 1500)
                    log(f"сброс: лишний ответ {r[A_HDR]} — выброшен")
            except TimeoutError:
                pass

    # --- B-канал ---
    def lcd_control(self, mode):
        payload = bytes([mode, 100, self.rotation, 0, 0, 0, 0, self.fps])  # яркость фикс. 100 — не управляем
        return self.send_b(LCD_CONTROL, payload, CONTROL_ACK_MS)

    def apply_settings(self):
        """apply_lcd_settings: mode=1 (Application)."""
        return self.lcd_control(MODE_APPLICATION)

    def _count(self, data):
        f = self.frames
        f["n"] += 1
        f["bytes"] += len(data)
        f["max"] = max(f["max"], len(data))
        if f["since"] is None:
            f["since"] = time.monotonic()

    def send_jpeg(self, jpeg):
        """send_jpeg: файл целиком чанками."""
        self._count(jpeg)
        return self.send_b(SEND_JPEG, jpeg)

    def send_h264(self, access_unit):
        """send_h264_frame: один access unit чанками."""
        self._count(access_unit)
        return self.send_b(SEND_H264, access_unit)

    def is_available(self):
        """is_lcd_available: 0x17. Нет ответа за секунду = доступен; ответ
        data_len=1, payload 00 = доступен."""
        with self._lock:
            self.h.write(b_packet(LCD_AVAILABLE, 0, 0, b""))
            while True:
                r = self._read(1000)
                if not r:
                    return True
                self._take(r)
                if r[1] == LCD_AVAILABLE:
                    return len(r) > B_HDR and r[B_HDR] == 0

    # --- порядок старта ---
    def initialize(self, settle=INIT_SETTLE_S):
        """initialize_device: пауза 10 с -> прошивка -> handshake -> читатель
        -> 2 с -> LCD control mode=1."""
        log(f"пауза {settle:g} с — устройство устаканивается")
        time.sleep(settle)
        log("прошивка: " + self.firmware())
        fan, pump, valid, temp = parse_handshake(self.a_command(HANDSHAKE))
        log(f"handshake: fan={fan} pump={pump} temp={temp} (valid={valid})")
        self.start_reader()
        time.sleep(INIT_PAUSE_S)
        reply = self.apply_settings()
        log("LCD control mode=1: " + ack_text(reply, self.ops[-1]))

def ack_text(reply, op):
    if reply is None:
        return "устройство не ответило"
    return f"эхо {len(reply)} Б ({reply[:12].hex(' ')}), ждущий ответ {'есть' if op[4] else 'нет'}"


def show_stale(stale):
    if stale:
        log("в очереди с прошлого сеанса: " + ", ".join(
            f"cmd=0x{r[1]:02x} {len(r)} Б [{bytes(r[:12]).hex(' ')}]" for r in stale))


def wait_after_reset(watch=RESET_WATCH_S, quiet=RESET_QUIET_S):
    """Тишина после сброса: ничего не шлём, пока устройство не провисит на шине
    quiet секунд подряд без исчезновений (и всего не меньше watch секунд)."""
    started = last_change = time.monotonic()
    gone = False
    while True:
        now = time.monotonic()
        present = bool(hid.enumerate(VID, PID))
        if present and gone:
            log("устройство вернулось на шину")
            last_change, gone = now, False
        elif not present and not gone:
            log("устройство ушло с шины — перезапускается")
            last_change, gone = now, True
        if not gone and now >= max(started + watch, last_change + quiet):
            return
        if gone and now - last_change > 20:
            raise RuntimeError("устройство не вернулось на шину за 20 с после сброса")
        time.sleep(0.25)


def clean_start(reset=True, fps=MAX_FPS, settle=INIT_SETTLE_S):
    """Чистый старт: сброс -> тишина -> initialize(). mode=1 уже применён."""
    if reset:
        lcd = AioLCD()
        try:
            show_stale(lcd.drain())
            ok = lcd.reset()
        finally:
            lcd.close()
        if not ok:
            raise RuntimeError("сброс не подтверждён устройством")
        wait_after_reset()
    lcd = AioLCD(fps=fps)
    try:
        lcd.initialize(settle)
    except Exception:
        lcd.close()
        raise
    return lcd


def report(lcd):
    """Сводка обмена: что устройство отвечало на наши команды."""
    ops, rx, f = list(lcd.ops), list(lcd.rx), lcd.frames
    t_show = f["since"] if f["since"] is not None else float("inf")
    named = [x for x in rx if x[1] != HANDSHAKE]
    before = Counter(f"0x{c:02x}/{ln}" for (t, c, ln, _) in named if t < t_show)
    if before:
        log("ответы до показа (не handshake): " + ", ".join(f"{k} ×{n}" for k, n in before.items()))
    log(f"кадров отправлено: {f['n']} ({f['bytes']} Б, макс. {f['max']} Б)")
    controls = [o for o in ops if o[1] == LCD_CONTROL]
    if not controls:
        return
    t0 = controls[0][0]                               # первый LCD control
    extra = [x for x in named if x[0] >= t0 and x[0] < t_show]
    first = extra[0] if extra else None
    log("LCD control mode=1: " + (f"первый ответ cmd=0x{first[1]:02x} {first[2]} Б "
                                  f"через {first[0] - t0:.2f} с" if first else "ответа нет"))
    during = Counter(f"0x{c:02x}/{ln}" for (t, c, ln, _) in named if t >= t_show)
    log(f"ответов с начала показа (не handshake): {sum(during.values())}"
        + (" — " + ", ".join(f"{k} ×{n}" for k, n in during.items()) if during else ""))


def prepare_image(path, quality=85):
    """Картинка -> JPEG 480x480 (jpeg_quality 85), поворот под монтаж помпы."""
    from PIL import Image, ImageOps

    im = Image.open(path).convert("RGB")
    if im.size != (WIDTH, HEIGHT):
        im = ImageOps.pad(im, (WIDTH, HEIGHT), Image.LANCZOS)
    if LCD_ROTATION:
        im = im.rotate(LCD_ROTATION)
    while True:
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=quality)
        if len(buf.getvalue()) <= MAX_FRAME or quality <= 40:
            return buf.getvalue()
        quality -= 10


def jpeg_bytes(im, quality=85):
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def cleaner_cycle(fps=MAX_FPS):
    """pixel_cleaner (lianli-media/src/pixel_cleaner.rs): 5-с цикл — мигание
    чёрный/белый 1.5 с, серый шум 1.5 с, затем красный/зелёный/синий/белый/серый.
    Список (PIL RGB 480x480, качество JPEG)."""
    import os
    from PIL import Image
    n = lambda s: max(1, int(s * fps))
    frames = []
    for i in range(n(1.5)):
        frames.append((Image.new("RGB", (WIDTH, HEIGHT), (0, 0, 0) if i % 2 else (255, 255, 255)), 85))
    for _ in range(n(1.5)):
        noise = Image.frombytes("L", (WIDTH, HEIGHT), os.urandom(WIDTH * HEIGHT))
        frames.append((noise.convert("RGB"), 60))
    for col in ((255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255), (128, 128, 128)):
        for _ in range(n(0.4)):
            frames.append((Image.new("RGB", (WIDTH, HEIGHT), col), 85))
    return frames


class Stream:
    """Живой экран (encoder_libx264 + stream_h264_reader): картинка обновляется
    раз в data_interval секунд. Режим «пачки» (burst>1): при каждом обновлении
    кадр пишется в кодировщик burst раз подряд — пачка access unit уходит
    устройству залпом, ОБА буфера панели получают свежий кадр сразу, и всю
    паузу до следующего обновления панель листает два ОДИНАКОВЫХ буфера —
    дёргаться нечему. Панель листает свои два буфера сама с высокой скоростью,
    поэтому редкая одиночная подача (2–5 AUs/с разрозненно) даёт подёргивания
    и пропуски (проверено 17.12), а пачки — нет."""

    def __init__(self, send, fps=MAX_FPS, data_interval=1.0, burst=1):
        self.send = send
        self.fps = max(1, min(MAX_FPS, int(fps)))
        self.data_interval = data_interval
        self.burst = max(1, int(burst))
        self._last_au = None
        self.stats = {"frames": 0, "au": 0, "bytes": 0, "max_au": 0}
        self.fail = None

    def run(self, render, hold=None):
        """render() отдаёт RGBA WIDTHxHEIGHT; hold — сколько секунд показывать."""
        enc = subprocess.Popen(encoder_cmd(self.fps), stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        sender = threading.Thread(target=self._send_stream, args=(enc.stdout,), daemon=True)
        sender.start()
        started = time.monotonic()
        next_data, next_status, frame = 0.0, started + 60, None
        try:
            while not self.fail and (hold is None or time.monotonic() - started < hold):
                now = time.monotonic()
                if now >= next_data:
                    next_data = now + self.data_interval
                    try:
                        frame = render()
                    except Exception as e:
                        log(f"рендер не удался, остаётся прошлый кадр: {e}")
                    if frame is not None:
                        for _ in range(self.burst):
                            enc.stdin.write(frame)
                            self.stats["frames"] += 1
                if now >= next_status:
                    next_status = now + 60
                    s = self.stats
                    log(f"поток идёт: access units {s['au']}, {s['au'] / (now - started):.1f}/с"
                        + f" (пачки по {self.burst} раз в {self.data_interval} с)")
                time.sleep(max(0.02, min(next_data, next_status) - time.monotonic()))
            enc.stdin.close()
            enc.wait(timeout=10)
            sender.join(timeout=10)
        finally:
            if enc.poll() is None:
                enc.kill()
            enc.stdout.close()
            err = enc.stderr.read().decode("utf-8", "replace").strip()
            enc.stderr.close()
        s = self.stats
        spent = max(time.monotonic() - started, 1e-6)
        log(f"поток окончен: кадров {s['frames']}, access units {s['au']} "
            f"({s['au'] / spent:.1f}/с), {s['bytes']} Б, макс. {s['max_au']} Б"
            + (f"; СБОЙ: {self.fail}" if self.fail else "")
            + (f"; ffmpeg: {err[:200]}" if err else ""))

    def _send_stream(self, out):
        buf = b""
        try:
            while True:
                chunk = out.read1(65536)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > MAX_AU:
                    raise RuntimeError("access unit больше 4 МиБ — в потоке нет границ")
                while True:
                    split = find_au_split(buf)
                    if split is None:
                        break
                    au, buf = buf[:split], buf[split:]
                    self._send(au)
            if buf:
                self._send(buf)
        except Exception as e:
            self.fail = repr(e)

    def _send(self, access_unit):
        now = time.monotonic()
        if self._last_au is not None:
            gap = now - self._last_au
            if gap > max(1.0, self.data_interval * 1.5):
                # кадр ушёл с хоста позже положенного интервала — это ЛОКАЛЬНЫЙ
                # issue; if the log has none of these while the user sees skips —
                # теряется уже В ПАНЕЛИ (декодер/вывод)
                log(f"АНОМАЛИЯ: промежуток между кадрами {gap:.2f} с (норма ~{self.data_interval:g} с)")
        self._last_au = now
        self.send(access_unit)
        s = self.stats
        s["au"] += 1
        s["bytes"] += len(access_unit)
        s["max_au"] = max(s["max_au"], len(access_unit))


class NoDevice:
    """Для --dry-run: рендер без устройства."""

    def handshake(self, max_age=0):
        return 0, 0, False, None


_GPU_CACHE = {"at": 0.0, "v": None}


def _gpu_stats():
    """nvidia-smi: temp, power.draw, vram used/total MiB (или None).
    Кэш на 1 с: рендер идёт fps раз/с, а опрос драйвера достаточно
    делать раз в секунду (данные на экране и так меняются медленно)."""
    now = time.monotonic()
    if now - _GPU_CACHE["at"] < 1.0:
        return _GPU_CACHE["v"]
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=temperature.gpu,power.draw,memory.used,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=2).stdout.strip().split("\n")[0]
        t, p, mu, mt = [x.strip() for x in out.split(",")]
        v = {"t": float(t), "w": float(p.replace("W", "") or 0),
             "vram_u": float(mu), "vram_t": float(mt)}
    except Exception:
        v = None
    _GPU_CACHE["at"] = now
    _GPU_CACHE["v"] = v
    return v


def _cpu_watts():
    """RAPL package-0: средняя мощность с прошлого вызова (или None в первый)."""
    st = _cpu_watts.__dict__
    try:
        uj = int(open("/sys/class/powercap/intel-rapl:0/energy_uj").read())
    except Exception:
        return None
    t = time.time()
    if "uj" not in st or t - st.get("t", 0) < 0.5:
        st.update(uj=uj, t=t)
        return None
    w = (uj - st["uj"]) / 1e6 / (t - st["t"])
    st.update(uj=uj, t=t)
    return w if 0 < w < 1000 else None


def monitor_image(aio):
    """Экран мониторинга 480x480 -> PIL.Image (без поворота)."""
    import datetime
    import glob
    from PIL import Image, ImageDraw, ImageFont

    # --- данные ---
    cpu_t = None
    try:
        for d in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
            if open(f"{d}/name").read().strip() == "k10temp":
                cpu_t = int(open(f"{d}/temp1_input").read()) / 1000
                break
    except Exception:
        pass
    gpu = _gpu_stats()
    cpu_w = _cpu_watts()
    load1, load5 = open("/proc/loadavg").read().split()[:2]
    mem = {}
    for line in open("/proc/meminfo"):
        k, v = line.split(":")
        mem[k] = int(v.strip().rstrip(" kB"))
    ram_used_gb = (mem["MemTotal"] - mem["MemAvailable"]) / 1e6
    ram_total_gb = mem["MemTotal"] / 1e6
    up_h = int(float(open("/proc/uptime").read().split()[0])) // 3600
    up_d = up_h // 24
    pump = cool = None
    try:
        fan, pump, valid, cool = aio.handshake()
        if not valid or cool is None or not (10 <= cool <= 80):
            cool = None  # датчик жидк. иногда отдаёт мусор (1.0°C)
        if pump == 0:
            pump = None
    except Exception:
        pass
    now = datetime.datetime.now().strftime("%H:%M:%S")

    # --- рендер ---
    def font(size):
        for path in ("/usr/share/fonts/google-noto-vf/NotoSans[wght].ttf",
                     "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf"):
            try:
                f = ImageFont.truetype(path, size)
                try:
                    f.set_variation_by_name("Bold")
                except Exception:
                    pass
                return f
            except Exception:
                continue
        return ImageFont.load_default()

    def tcol(t):
        return (0, 230, 120) if t < 60 else (255, 200, 0) if t < 75 else (255, 70, 60)

    f_temp = font(68)
    f_w = font(50)
    f_med = font(38)
    f_sm = font(27)
    f_lbl = font(24)
    im = Image.new("RGB", (WIDTH, HEIGHT), (8, 12, 20))
    d = ImageDraw.Draw(im)
    d.rectangle([6, 6, 474, 474], outline=(0, 150, 255), width=3)

    d.text((26, 20), os.uname().nodename, font=f_med, fill=(130, 200, 255))
    d.text((454, 26), now, font=f_sm, fill=(150, 150, 160), anchor="ra")

    # колонки CPU | GPU: ватты крупно, под ними температура
    d.text((120, 74), "CPU", font=f_lbl, fill=(150, 150, 160), anchor="mm")
    d.text((360, 74), "GPU", font=f_lbl, fill=(150, 150, 160), anchor="mm")

    d.text((120, 116), f"{cpu_w:.0f} W" if cpu_w else "… W", font=f_w, fill=(120, 220, 255), anchor="mm")
    d.text((360, 116), f"{gpu['w']:.0f} W" if gpu else "… W", font=f_w, fill=(120, 220, 255), anchor="mm")

    d.text((120, 186), f"{cpu_t:.0f}°" if cpu_t is not None else "—", font=f_temp,
           fill=tcol(cpu_t) if cpu_t is not None else (255, 255, 255), anchor="mm")
    d.text((360, 186), f"{gpu['t']:.0f}°" if gpu else "—", font=f_temp,
           fill=tcol(gpu["t"]) if gpu else (255, 255, 255), anchor="mm")
    d.line([240, 62, 240, 216], fill=(60, 80, 100), width=2)

    parts = [x for x in (cpu_w, gpu and gpu["w"]) if x]
    total_s = f"≈ {sum(parts) + 60:.0f} W" if parts else "≈ … W"
    if pump and cool:
        pump_s = f"{pump} rpm · {cool:.1f}°C"
    elif pump:
        pump_s = f"{pump} rpm"
    elif cool:
        pump_s = f"{cool:.1f}°C"
    else:
        pump_s = "—"
    rows = [
        ("Потребл.", total_s),
        ("VRAM", f"{gpu['vram_u'] / 1024:.1f} / {gpu['vram_t'] / 1024:.0f} ГБ" if gpu else "—"),
        ("RAM", f"{ram_used_gb:.1f} / {ram_total_gb:.0f} ГБ"),
        ("Нагр.", f"{float(load1):.2f} / {float(load5):.2f}"),
        ("Помпа", pump_s),
        ("Аптайм", f"{up_d}д {up_h % 24}ч"),
    ]
    y = 232
    for label, val in rows:
        d.text((34, y), label, font=f_sm, fill=(120, 170, 220))
        d.text((446, y), val, font=f_sm, fill=(230, 230, 235), anchor="ra")
        y += 40
    return im


def _turned(im):
    return im.rotate(LCD_ROTATION) if LCD_ROTATION else im


def render_monitor(aio):
    """Экран мониторинга -> JPEG bytes."""
    buf = io.BytesIO()
    _turned(monitor_image(aio)).save(buf, "JPEG", quality=88)
    return buf.getvalue()


def run_jpeg_monitor(lcd, interval):
    """Картинка мониторинга кадром JPEG раз в interval секунд. Перед кадром —
    check_and_recover_lcd: если экран выпал из режима Application, mode=1 заново."""
    while True:
        if not lcd.is_available():
            log("экран недоступен (0x17) — шлю mode=1 заново")
            lcd.apply_settings()
        lcd.send_jpeg(render_monitor(lcd))
        log(f"кадр отправлен (№{lcd.frames['n']})")
        time.sleep(interval)


def run_cleaner(lcd, n):
    """N циклов чистильщика на устройстве (снижает мерцание/остаточные изображения)."""
    if n <= 0:
        return
    cycle = cleaner_cycle()
    for c in range(n):
        for im, q in cycle:
            t0 = time.monotonic()
            lcd.send_jpeg(jpeg_bytes(im, q))
            time.sleep(max(0, 1.0 / MAX_FPS - (time.monotonic() - t0)))
    log(f"чистильщик: {n} цикл(ов) перед показом")


def build_parser():
    p = argparse.ArgumentParser(
        prog="aio_lcd.py", description="Lian Li HydroShift LCD screen tool.",
        epilog=__doc__.split("Usage:")[1].split("Ключи:")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("info", help="помпа, жидкость, прошивка")
    sub.add_parser("reset", help="сброс и пауза, пока устройство перезапустится")
    for name, text in (("static", "чистый старт (сброс + init) и одна картинка"),
                       ("jpeg", "то же, что static, но по умолчанию без сброса")):
        s = sub.add_parser(name, help=text)
        s.add_argument("image")
        s.add_argument("--reset", action=argparse.BooleanOptionalAction, default=name == "static")
        s.add_argument("--hold", type=float, help="сколько секунд показывать (по умолчанию — до остановки)")
    s = sub.add_parser("stream", help="чистый старт и живой поток H.264 с мониторингом")
    s.add_argument("fps", nargs="?", type=int, default=MAX_FPS)
    s.add_argument("--reset", action=argparse.BooleanOptionalAction, default=True)
    s.add_argument("--hold", type=float, help="сколько секунд показывать (по умолчанию — до остановки)")
    s.add_argument("--dry-run", action="store_true", help="без устройства: кодировщик и резак кадров")
    s.add_argument("--clean", type=int, default=0, metavar="N", help="N циклов чистильщика перед показом (снижает мерцание)")
    m = sub.add_parser("monitor", help="служба: мониторинг на экране")
    m.add_argument("interval", nargs="?", default="10",
                   help="интервал кадров JPEG, с; либо h264 — живой поток")
    m.add_argument("fps", nargs="?", type=int, help="частота потока для monitor h264")
    m.add_argument("--reset", action=argparse.BooleanOptionalAction, default=True)
    m.add_argument("--clean", type=int, default=0, metavar="N", help="N циклов чистильщика перед показом (снижает мерцание)")
    m.add_argument("--brightness", type=int, default=None, metavar="N",
                   help="яркость N%% — ОДИН пакет mode=4 при старте монитора, дальше яркость не трогаем")
    m.add_argument("--refresh", type=float, default=1.0, metavar="С",
                   help="обновление содержимого раз в С секунд (для h264; 1 = каждую секунду)")
    m.add_argument("--burst", type=int, default=1, metavar="N",
                   help="пачка из N одинаковых кадров при каждом обновлении (обнуляет дёрганье редкой подачи)")
    cl = sub.add_parser("clean", help="чистильщик остаточного изображения (pixel_cleaner): циклы ч/б+шум+цвета")
    cl.add_argument("--reset", action=argparse.BooleanOptionalAction, default=True)
    cl.add_argument("--cycles", type=int, default=3, help="сколько 5-с циклов (по умолчанию 3)")
    return p


def main():
    args = build_parser().parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        if args.cmd == "info":
            lcd = AioLCD()
            try:
                show_stale(lcd.drain())
                fan, pump, valid, temp = lcd.handshake(max_age=0)
                print(f"fan={fan} rpm, pump={pump} rpm, coolant={temp}°C (valid={valid})")
                print("firmware:", lcd.firmware())
            finally:
                lcd.close()
        elif args.cmd == "reset":
            lcd = AioLCD()
            try:
                show_stale(lcd.drain())
                ok = lcd.reset()
            finally:
                lcd.close()
            if not ok:
                raise RuntimeError("сброс не подтверждён устройством")
            wait_after_reset()
            log("сброс завершён")
        elif args.cmd in ("static", "jpeg"):
            jpeg = prepare_image(args.image)
            lcd = clean_start(args.reset)
            try:
                log(f"картинка: JPEG {len(jpeg)} Б; {ack_text(lcd.send_jpeg(jpeg), lcd.ops[-1])}")
                log("НА ЭКРАНЕ: картинка" + (f", показываю {args.hold:g} с" if args.hold else ""))
                if args.hold:
                    time.sleep(args.hold)
                else:
                    threading.Event().wait()
            finally:
                lcd.close()
                report(lcd)
        elif args.cmd == "stream":
            lcd = None if args.dry_run else clean_start(args.reset, fps=args.fps)
            try:
                if lcd:
                    run_cleaner(lcd, args.clean)
                stream = Stream((lambda au: None) if args.dry_run else lcd.send_h264, args.fps,
                                data_interval=(1.0 / (args.fps or MAX_FPS)))
                what = "(dry-run, без устройства)" if args.dry_run else ""
                log(f"НА ЭКРАНЕ: живой поток H.264 {stream.fps} fps{what}"
                    + (f", показываю {args.hold:g} с" if args.hold else ""))
                stream.run(lambda: _turned(monitor_image(lcd or NoDevice())).convert("RGBA").tobytes(),
                           args.hold)
            finally:
                if lcd:
                    lcd.close()
                    report(lcd)
        elif args.cmd == "monitor":
            live = args.interval == "h264"
            lcd = clean_start(args.reset, fps=args.fps or MAX_FPS if live else MAX_FPS)
            try:
                run_cleaner(lcd, args.clean)
                if args.brightness is not None:
                    br = max(0, min(100, int(args.brightness)))
                    payload = bytes([4, br, 0, 0, 0, 0, 0, lcd.fps])
                    log("LCDControl B 0x0C payload=" + payload.hex(" ")
                        + f" (mode=4, яркость {br} — один пакет при старте, дальше не трогаем)")
                    rep = lcd.send_b(LCD_CONTROL, payload, CONTROL_ACK_MS)
                    log("  ack: " + ack_text(rep, lcd.ops[-1]))
                if live:
                    stream = Stream(lcd.send_h264, lcd.fps,
                                    data_interval=args.refresh, burst=args.burst)
                    while True:
                        log("НА ЭКРАНЕ: живой поток H.264 с мониторингом")
                        stream.run(lambda: _turned(monitor_image(lcd)).convert("RGBA").tobytes())
                        if stream.fail:
                            raise RuntimeError(f"поток сорван: {stream.fail}")
                else:
                    log("НА ЭКРАНЕ: картинка мониторинга кадром JPEG")
                    run_jpeg_monitor(lcd, float(args.interval))
            finally:
                lcd.close()
        elif args.cmd == "clean":
            lcd = clean_start(args.reset)
            try:
                cycle = cleaner_cycle()
                log(f"чистильщик: {len(cycle)} кадров/цикл × {args.cycles}, темп {MAX_FPS} fps")
                for c in range(args.cycles):
                    for im, q in cycle:
                        t0 = time.monotonic()
                        lcd.send_jpeg(jpeg_bytes(im, q))
                        time.sleep(max(0, 1.0 / MAX_FPS - (time.monotonic() - t0)))
                    log(f"цикл {c + 1}/{args.cycles} готов")
                lcd.lcd_control(0)  # вернуть встроенную заставку для сравнения с baseline
                log("чистильщик завершён, экран возвращён на встроенный логотип")
            finally:
                lcd.close()
                report(lcd)
    except (OSError, RuntimeError, TimeoutError, ValueError) as e:
        raise SystemExit(f"ОШИБКА: {e}")


if __name__ == "__main__":
    main()
