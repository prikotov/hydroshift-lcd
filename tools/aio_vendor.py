#!/usr/bin/env python3
"""aio_vendor.py — точное воспроизведение потока родного L-Connect 3 v2.2.1
(LConnectService.Products.HydroShiftLCD.HydroShiftLCDController + WMSQLibAV,
декомпиляция 15.12 — см. КЛИЕНТ_LCD_реверс.md).

Чем это отличается от нашего канона (lian-li-linux):
  1. НЕТ сброса 0x8E и НЕТ mode=1 (Application) — вендор их не шлёт вообще.
  2. Яркость = единственный LCDControl с mode=4: [4, br, 0, 0,0,0,0, 24].
  3. H.264 идёт ПО C-КАНАЛУ (report 0x03, пакеты 512 Б, чанк 501) на fw>=1.2.
  4. Энкодер: libx264 profile baseline, preset ultrafast, CRF 25, gop=24,
     level 3.0, yuv420p — БЕЗ tune zerolatency (вендор: WMSQLibAV.cs).
  5. 0x17 (доступен?) раз в 2 с; handshake GET 0x81 раз в 1 с; фоновый читатель.
  6. Содержимое = НЕПРЕРЫВНЫЙ поток 24 fps (даже «статика» — поток).

Гигиена тестов: все байты управляющих пакетов пишутся в журнал ДО отправки,
кадры считаются, ключевые события логируются. «Что на экране» проверяем
фотографиями отдельно (shot-цепочка в AGENTS.md).

Команды:
  probe                          fw + handshake + 0x17 (ничего не меняет)
  stream --image f.png --hold С  вендор-поток статичной картинки
  brightness N                   только mode=4
Ключи stream: --brightness N (50 по умолчанию, как вендор), --fps 24,
--no-poll (не слать 0x17), --no-handshake.
"""
import argparse
import subprocess
import sys
import threading
import time
from collections import deque

import hid
from PIL import Image

VID, PID = 0x0416, 0x7398
WIDTH = HEIGHT = 480

A_SIZE, A_HDR = 64, 6                   # A-канал, report 0x01
B_SIZE, B_HDR = 1024, 11                # B-канал, report 0x02
C_SIZE, C_HDR = 512, 11                 # C-канал, report 0x03 — ВЕНДОРСКИЙ путь H.264
C_MAX = C_SIZE - C_HDR                  # 501

HANDSHAKE, GET_FIRMWARE = 0x81, 0x86
LCD_CONTROL, SEND_H264, LCD_AVAILABLE = 0x0C, 0x0D, 0x17
MODE_LCD_SETTING = 4

DEFAULT_BRIGHTNESS = 50                 # вендорский дефолт (LCDControlSetting)
FPS = 24                                # вендор: screenFrameTime = 41.667 мс
LCD_ROTATION = 270                      # как в aio_lcd: крутим в рендере


def log(msg):
    print(time.strftime("%H:%M:%S.") + f"{int(time.time()*1000)%1000:03d}", msg,
          flush=True)


def c_packet(cmd, total, num, chunk):
    """C-пакет вендора (CCommandPacket): 512 Б, заголовок 11, чанк 501."""
    pkt = bytearray(C_SIZE)
    pkt[0], pkt[1] = 0x03, cmd
    pkt[2:6] = total.to_bytes(4, "big")
    pkt[6:9] = num.to_bytes(3, "big")
    pkt[9:11] = len(chunk).to_bytes(2, "big")
    pkt[C_HDR:C_HDR + len(chunk)] = chunk
    return bytes(pkt)


def b_packet(cmd, total, num, chunk):
    pkt = bytearray(B_SIZE)
    pkt[0], pkt[1] = 0x02, cmd
    pkt[2:6] = total.to_bytes(4, "big")
    pkt[6:9] = num.to_bytes(3, "big")
    pkt[9:11] = len(chunk).to_bytes(2, "big")
    pkt[B_HDR:B_HDR + len(chunk)] = chunk
    return bytes(pkt)


def a_packet(cmd, data=b""):
    pkt = bytearray(A_SIZE)
    pkt[0], pkt[1] = 0x01, cmd
    pkt[5] = len(data)
    pkt[A_HDR:A_HDR + len(data)] = data
    return bytes(pkt)


def find_au_split(data):
    """Граница следующего access unit (как в aio_lcd.py / controller.rs):
    AUD (9), а если AUD в потоке нет — среза (1/5). Верно обрабатывает
    SPS/PPS перед первым AUD."""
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


class VendorLCD:
    """Транспорт вендора: фоновый читатель A, команды под одним замком."""

    def __init__(self):
        self.h = hid.Device(vid=VID, pid=PID)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._reader = None
        self._handshake = None
        self.frames = {"n": 0, "bytes": 0, "chunks": 0, "max": 0, "since": None}

    def close(self):
        self._stop.set()
        if self._reader:
            self._reader.join(timeout=2)
        with self._lock:
            self.h.close()

    # --- транспорт ---
    def start_reader(self):
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self):
        while not self._stop.is_set():
            try:
                # HID-устройство нельзя читать одновременно из фонового потока
                # и из lcd_control/is_available: ответы иначе недетерминированно
                # перехватывает не тот поток. Тот же общий замок, что у записи.
                with self._lock:
                    r = self.h.read(64, timeout_ms=100)
            except Exception:
                break
            if r and r[0] == 1 and r[1] == HANDSHAKE and len(r) >= 11:
                fan = (r[6] << 8) | r[7]
                pump = (r[8] << 8) | r[9]
                self._handshake = (fan, pump, r[10], r[11], time.monotonic())

    def _read(self, size, timeout_ms):
        # hid backend here accepts timeout in ms
        return bytes(self.h.read(size, timeout=max(0, int(timeout_ms))))

    def drain_a(self, seconds=0.2):
        end = time.monotonic() + seconds
        n = 0
        while time.monotonic() < end:
            r = self._read(64, 20)
            if r:
                n += 1
        return n

    def drain_all(self, seconds=0.25):
        """Выбросить старые A/B/C-ответы перед новым сеансом.

        Без этого первый ответ 0x86/0x17 может на самом деле относиться к
        прошлому процессу; именно так получались «пустая прошивка» и ложный
        признак занятости. Входной HID-отчёт читаем максимальным буфером.
        """
        end = time.monotonic() + seconds
        n = 0
        while time.monotonic() < end:
            with self._lock:
                r = self._read(1024, 20)
            if r:
                n += 1
        return n

    # --- A-канал (вендор: таймаут чтения 1000, прошивка 3000) ---
    def get_firmware(self):
        with self._lock:
            self.h.write(a_packet(GET_FIRMWARE))
            found = []
            end = time.monotonic() + 5.0
            while len(found) < 2 and time.monotonic() < end:
                r = self._read(64, 500)
                if r and len(r) >= 6 and r[0] == 1 and r[1] == GET_FIRMWARE:
                    found.append(r)
        return (found + [b"", b""])[:2]

    def get_handshake(self):
        with self._lock:
            self.h.write(a_packet(HANDSHAKE))
            end = time.monotonic() + 2.0
            while time.monotonic() < end:
                r = self._read(64, 300)
                if r and r[0] == 1 and r[1] == HANDSHAKE:
                    return r
        return None

    def send_handshake_get(self):
        with self._lock:
            self.h.write(a_packet(HANDSHAKE))

    # --- B-канал (LCDControl, 0x17) ---
    def lcd_control(self, payload, ack_ms=1000):
        log(f"LCDControl B 0x0C payload={payload.hex(' ')} (ack {ack_ms} мс)")
        with self._lock:
            self.h.write(b_packet(LCD_CONTROL, len(payload), 0, payload))
            end = time.monotonic() + ack_ms / 1000
            while time.monotonic() < end:
                r = self._read(512, 50)
                if r and len(r) >= 11:
                    return r
        return None

    def is_available(self):
        log("0x17 IsLCDAvailable (пустой B-пакет)")
        with self._lock:
            self.h.write(b_packet(LCD_AVAILABLE, 0, 0, b""))
            end = time.monotonic() + 1.0
            while time.monotonic() < end:
                r = self._read(512, 100)
                if r and len(r) >= 11 and r[1] == LCD_AVAILABLE:
                    ok = len(r) > C_HDR and r[C_HDR] == 0
                    return ok
        return None

    # --- H.264: вендор шлёт по C-каналу (fw>=1.2), фолбэк — по B (fw<1.2) ---
    def send_h264(self, au, channel="c", skim_ms=20):
        if channel == "c":
            size, hdr, pkt_fn = C_SIZE, C_HDR, c_packet
        else:
            size, hdr, pkt_fn = B_SIZE, B_HDR, b_packet
        chunks = [au[off:off + size - hdr] for off in range(0, len(au), size - hdr)]
        with self._lock:
            for num, chunk in enumerate(chunks):
                pkt = pkt_fn(SEND_H264, len(au), num, chunk)
                written = self.h.write(pkt)
                if written != len(pkt):
                    raise IOError(f"HID write H.264: {written} из {len(pkt)} байт")
            # вендор: readCommand(512, 20) — короткое вычитывание после кадра
            end = time.monotonic() + skim_ms / 1000
            while time.monotonic() < end:
                self._read(512, 5)
        f = self.frames
        f["n"] += 1
        f["bytes"] += len(au)
        f["chunks"] += len(chunks)
        f["max"] = max(f["max"], len(au))
        if f["since"] is None:
            f["since"] = time.monotonic()

    def send_h264_c(self, au, skim_ms=20):
        self.send_h264(au, "c", skim_ms)


def vendor_encoder_cmd(fps):
    """WMSQLibAV.Init: baseline, ultrafast, crf 25, gop=fps, level 3.0,
    yuv420p; вход BGRA -> sws. БЕЗ zerolatency."""
    return [
        "ffmpeg", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "bgra", "-s", f"{WIDTH}x{HEIGHT}",
        "-framerate", str(fps), "-i", "pipe:0",
        "-vf", "format=yuv420p",
        "-c:v", "libx264", "-profile:v", "baseline", "-preset", "ultrafast",
        "-crf", "25", "-g", str(fps), "-level", "3.0",
        "-an", "-f", "h264", "pipe:1",
    ]


def make_test_frame(text1, text2):
    """Статичный кадр 480x480 (поворот LCD_ROTATION, как весь наш софт)."""
    im = Image.new("RGB", (WIDTH, HEIGHT), (16, 16, 24))
    px = im.load()
    for (x0, y0, c) in ((0, 0, (255, 40, 40)), (WIDTH - 60, 0, (40, 255, 40)),
                        (0, HEIGHT - 60, (40, 80, 255)),
                        (WIDTH - 60, HEIGHT - 60, (255, 220, 0))):
        for y in range(y0, y0 + 60):
            for x in range(x0, x0 + 60):
                px[x, y] = c
    try:
        from PIL import ImageDraw, ImageFont
        dr = ImageDraw.Draw(im)
        try:
            f_big = ImageFont.truetype("/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf", 56)
            f_mid = ImageFont.truetype("/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf", 34)
        except Exception:
            f_big = f_mid = None
        if f_big:
            dr.text((240, 175), text1, font=f_big, fill=(255, 255, 255), anchor="mm")
            dr.text((240, 265), text2, font=f_mid, fill=(255, 255, 255), anchor="mm")
        else:
            dr.text((150, 200), text1, fill=(255, 255, 255))
    except Exception:
        pass
    return im.rotate(LCD_ROTATION).convert("RGBA").tobytes("raw", "BGRA")


def cmd_probe(args):
    lcd = VendorLCD()
    try:
        r1, r2 = lcd.get_firmware()
        if r1:
            log("прошивка: " + bytes(r1[A_HDR:]).split(b"\0")[0].decode("utf-8", "replace"))
        if r2:
            log("дата:    " + bytes(r2[A_HDR:]).split(b"\0")[0].decode("utf-8", "replace"))
        hs = lcd.get_handshake()
        if hs:
            fan = (hs[6] << 8) | hs[7]
            pump = (hs[8] << 8) | hs[9]
            log(f"handshake: fan={fan} pump={pump} valid={hs[10]} temp={hs[11]}.{hs[12]}")
        lcd.start_reader()
        av = lcd.is_available()
        log(f"0x17 доступен: {av}")
    finally:
        lcd.close()


def cmd_brightness(args):
    lcd = VendorLCD()
    try:
        lcd.start_reader()
        payload = bytes([MODE_LCD_SETTING, max(0, min(100, args.brightness)), 0, 0, 0, 0, 0, FPS])
        r = lcd.lcd_control(payload)
        log("ответ: " + (bytes(r).hex(" ") if r else "нет за 1 с"))
    finally:
        lcd.close()


def cmd_testcolor(args):
    """mode=5 (LcdTest): статичная подсветка-цвет, машина качания её не трогает.
    Яркость задаётся mode=4. Работает после периода тишины (машина качания
    успокаивается без трафика); контент поверх снова заводит качание."""
    lcd = VendorLCD()
    try:
        lcd.start_reader()
        # яркость: mode=4 (тест-заливка берёт яркость из сохранённой LcdSetting)
        p1 = bytes([MODE_LCD_SETTING, max(0, min(100, args.brightness)), 0, 0, 0, 0, 0, FPS])
        log("LCDControl B 0x0C payload=%s (mode=4, яркость %d)" %
            (p1.hex(" "), args.brightness))
        lcd.lcd_control(p1)
        time.sleep(0.5)
        payload = bytes([5, max(0, min(100, args.brightness)), 3, 1,
                         max(0, min(255, args.r)), max(0, min(255, args.g)),
                         max(0, min(255, args.b)), FPS])
        log("LCDControl B 0x0C payload=%s (mode=5, статичный цвет %d,%d,%d)" %
            (payload.hex(" "), args.r, args.g, args.b))
        r = lcd.lcd_control(payload)
        log("ответ: " + (bytes(r).hex(" ") if r else "нет за 1 с"))
    finally:
        lcd.close()


def cmd_stream(args):
    hold = args.hold
    log(f"=== ВЕНДОР-ПОТОК: brightness={args.brightness} fps={args.fps} hold={hold}с "
        f"канал={args.channel} poll0x17={not args.no_poll} ===")
    if args.image:
        # Раньше --image только объявлялся, но игнорировался. Для проверки
        # реального мониторинга файл действительно должен попасть в энкодер.
        with Image.open(args.image) as src:
            im = src.convert("RGB")
            if im.size != (WIDTH, HEIGHT):
                from PIL import ImageOps
                im = ImageOps.pad(im, (WIDTH, HEIGHT), Image.Resampling.LANCZOS)
            frame = im.rotate(args.rotation).convert("RGBA").tobytes("raw", "BGRA")
        log(f"источник кадра: {args.image}, поворот {args.rotation}°")
    else:
        frame = make_test_frame(args.text1, args.text2)

    lcd = VendorLCD()
    stale = lcd.drain_all()
    if stale:
        log(f"выброшено старых HID-ответов: {stale}")

    enc = subprocess.Popen(vendor_encoder_cmd(args.fps),
                           stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    sender_errors = []

    def enc_reader_impl():
        buf = bytearray()
        au_n = 0
        t0 = time.monotonic()
        while True:
            chunk = enc.stdout.read1(65536)   # как в aio_lcd: что есть в трубе
            if not chunk:
                break
            buf += chunk
            while True:
                at = find_au_split(buf)
                if at is None:
                    break
                au = bytes(buf[:at])
                del buf[:at]
                au_n += 1
                lcd.send_h264(au, args.channel)
                if au_n % 96 == 1:
                    dt = time.monotonic() - t0
                    avg = lcd.frames["bytes"] / max(1, lcd.frames["n"])
                    log(f"AU#{au_n} t={dt:5.1f}с размер={len(au)}Б "
                        f"отправлено={lcd.frames['n']} ср.кадр={avg:.0f}Б")
        if buf:                      # хвост после EOF энкодера
            au_n += 1
            lcd.send_h264(bytes(buf), args.channel)
            log(f"AU#{au_n} (хвост) размер={len(buf)}Б")

    def enc_reader():
        try:
            enc_reader_impl()
        except Exception as e:
            sender_errors.append(e)
            log(f"!! отправка H.264 остановлена: {e!r}")

    threading.Thread(target=enc_reader, daemon=True).start()

    try:
        # --- старт вендора: 0x86 -> 0x81 -> mode=4 (БЕЗ сброса, БЕЗ mode=1) ---
        r1, r2 = lcd.get_firmware()
        if r1:
            log("прошивка: " + bytes(r1[A_HDR:]).split(b"\0")[0].decode("utf-8", "replace"))
        else:
            log("!! прошивка не ответила")
        hs = lcd.get_handshake()
        if hs:
            log(f"handshake: fan={(hs[6] << 8) | hs[7]} pump={(hs[8] << 8) | hs[9]}")
        lcd.start_reader()

        br = max(0, min(100, args.brightness))
        if args.test_bl:
            payload = bytes([1, br, 3, 1, 255, 255, 255, FPS])
        elif args.start_mode == 5:
            # Чистая, ранее не проверенная последовательность: LcdTest ДО
            # первого кадра, затем H.264 без промежуточного mode=1.
            payload = bytes([5, br, 0, 1, args.test_r, args.test_g, args.test_b, FPS])
        else:
            payload = bytes([args.start_mode, br, 0, 0, 0, 0, 0, FPS])
        log(f"LCDControl B 0x0C payload={payload.hex(' ')} "
            f"(start-mode={payload[0]}, enableTest={payload[3]})")
        control_at = None
        if args.control_after is not None:
            control_at = time.monotonic() + args.control_after
            log(f"LCDControl будет отправлен через {args.control_after:g} с ПОСЛЕ старта кадров")
            r = None
        elif args.no_control:
            log("LCDControl НЕ отправляется: сохраняем режим, установленный заранее")
            r = None
        else:
            r = lcd.lcd_control(payload)
        log("ответ LCDControl: " + (f"{len(r)} Б, cmd=0x{r[1]:02x}" if r else "нет/не ждали"))

        av = lcd.is_available()
        log(f"0x17 доступен: {av}")
        # Вендор запускает поток ДО первой проверки доступности: на чистом
        # устройстве 0x17 ещё возвращает «занят», а первые H.264-кадры как раз
        # инициализируют экран. Прерывать здесь было бы ошибкой; недоступность
        # проверяется только после того, как поток реально пошёл.

        # --- поток: вход 24 fps (как таймер скриншотов вендора, 41.667 мс) ---
        log(f">>> начало непрерывного H.264 по каналу {args.channel.upper()} <<<")
        period = 1.0 / args.fps
        next_t = time.monotonic()
        end = next_t + hold
        n = 0
        while time.monotonic() < end:
            if sender_errors:
                raise RuntimeError("поток не передаётся; смотри ошибку отправителя") from sender_errors[0]
            try:
                enc.stdin.write(frame)
            except BrokenPipeError:
                log("!! ffmpeg-stdin закрылся")
                break
            n += 1
            if control_at is not None and time.monotonic() >= control_at:
                log(f"отложенный LCDControl после {n} входных кадров")
                r = lcd.lcd_control(payload)
                log("ответ отложенного LCDControl: " +
                    (f"{len(r)} Б, cmd=0x{r[1]:02x}" if r else "нет за 1 с"))
                control_at = None
            next_t += period
            sl = next_t - time.monotonic()
            if sl > 0:
                time.sleep(sl)
            else:
                next_t = time.monotonic()
            if n % (args.fps * 2) == 0 and not args.no_poll:
                av = lcd.is_available()
                log(f"0x17 (поток идёт): {av}")
                if av is False:
                    raise RuntimeError("экран стал недоступен во время потока")
            if n % args.fps == 0 and not args.no_handshake:
                lcd.send_handshake_get()
        enc.stdin.close()
        enc.wait(timeout=10)
        f = lcd.frames
        rate = f["n"] / max(0.001, time.monotonic() - (f["since"] or time.monotonic()))
        log(f"=== КОНЕЦ: кадров {f['n']} ({rate:.1f}/с), байт {f['bytes']}, "
            f"чанков {f['chunks']}, макс.кадр {f['max']}Б ===")
        time.sleep(1.0)
        lcd.drain_a(0.5)
    finally:
        enc.kill()
        lcd.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("probe", help="fw + handshake + 0x17, ничего не меняет")
    p_br = sub.add_parser("brightness", help="только mode=4")
    p_tc = sub.add_parser("testcolor", help="статичный экран (mode=5): R G B [яркость] — только в чистом состоянии, до контента")
    p_tc.add_argument("r", type=int)
    p_tc.add_argument("g", type=int)
    p_tc.add_argument("b", type=int)
    p_tc.add_argument("brightness", nargs="?", type=int, default=50)
    p_br.add_argument("brightness", type=int)
    p_st = sub.add_parser("stream", help="вендор-поток: mode=4 + H.264 по C-каналу")
    p_st.add_argument("--image", help="JPEG/PNG 480x480; без него — тестовый кадр")
    p_st.add_argument("--rotation", type=int, default=LCD_ROTATION,
                      help="поворот загружаемой картинки, градусы против часовой")
    p_st.add_argument("--start-mode", type=int, choices=(0, 1, 2, 3, 4, 5), default=4,
                      help="LCDControl до потока; 5 = тестовая заливка ДО контента")
    p_st.add_argument("--test-r", type=int, default=255)
    p_st.add_argument("--test-g", type=int, default=255)
    p_st.add_argument("--test-b", type=int, default=255)
    p_st.add_argument("--brightness", type=int, default=DEFAULT_BRIGHTNESS)
    p_st.add_argument("--fps", type=int, default=FPS)
    p_st.add_argument("--hold", type=float, default=180)
    p_st.add_argument("--text1", default="L-CONNECT")
    p_st.add_argument("--text2", default="VENDOR MODE 15.12")
    p_st.add_argument("--channel", choices=("c", "b"), default="c")
    p_st.add_argument("--test-bl", action="store_true",
                      help="подсветка тест-паттерном (mode=1+enableTest): статичный свет без машины качания")
    p_st.add_argument("--no-control", action="store_true",
                      help="вообще не отправлять LCDControl перед потоком")
    p_st.add_argument("--control-after", type=float, metavar="С",
                      help="отправить выбранный LCDControl через С секунд после старта кадров")
    p_st.add_argument("--no-poll", action="store_true")
    p_st.add_argument("--no-handshake", action="store_true")
    args = ap.parse_args()
    if args.cmd == "probe":
        cmd_probe(args)
    elif args.cmd == "brightness":
        cmd_brightness(args)
    elif args.cmd == "testcolor":
        cmd_testcolor(args)
    elif args.cmd == "stream":
        cmd_stream(args)


if __name__ == "__main__":
    main()
