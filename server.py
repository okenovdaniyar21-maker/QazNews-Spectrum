#!/usr/bin/env python3
"""
Локальный веб-сервер QazNews Spectrum.

  python3 server.py               # http://localhost:8000, лента обновляется сама каждые 5 минут
  python3 server.py --every 15    # автообновление раз в 15 минут (0 — выключить)
  python3 server.py --ai-every 60 # новые запросы к OpenRouter не чаще раза в час (между ними — только кэш)

Обновление идёт в отдельном процессе с пониженным приоритетом: сервер продолжает
отдавать последнюю готовую ленту, пока собирается новая. Подробный журнал: data/refresh.log.

API:
  GET  /api/data                  последний анализ (data/stories.json); его скачивает APK
  GET  /api/health                короткая проверка связи для APK
  POST /api/refresh               запустить сбор+анализ+ИИ в фоне
  GET  /api/status                ход обновления (лог)
  GET  /api/search?q=НДС&w=30d    живой поиск темы по всем СМИ: сбор → анализ → ИИ
"""
import argparse
import gzip
import ipaddress
import json
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import ai
import analyzer
import collector
import run

ROOT = Path(__file__).resolve().parent
STATE = {"running": False, "log": [], "started": None, "finished": None, "error": None}
SEARCH_CACHE = {}
LOCK = threading.Lock()


AUTO = {"every": 0, "ai_every": 0, "next": None, "last_ok": None, "last_error": None}
PROC = {"current": None}


def log(msg, echo=True):
    if echo:
        print(msg, flush=True)
    STATE["log"] = (STATE["log"] + [time.strftime("%H:%M:%S ") + str(msg)])[-200:]


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts)) if ts else None


def refresh(window="2d", use_ai=True, quiet=False):
    """Сбор → анализ → ИИ в отдельном процессе run.py. Возвращает поток или False, если обновление уже идёт."""
    with LOCK:
        if STATE["running"]:
            return False
        STATE.update(running=True, log=[], started=time.time(), error=None)

    def work():
        env = os.environ | {"PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
        if not use_ai:
            env["OPENROUTER_MAX_REQUESTS"] = "0"  # только сохранённые ответы ИИ, без новых запросов
        flags = 0x08000000 | 0x00004000 if os.name == "nt" else 0  # без окна, пониженный приоритет
        try:
            with open(run.DATA / "refresh.log", "w", encoding="utf-8") as journal:
                proc = subprocess.Popen([sys.executable, "-u", str(ROOT / "run.py"), "--window", window],
                                        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, encoding="utf-8", errors="replace", creationflags=flags)
                PROC["current"] = proc
                for line in proc.stdout:
                    journal.write(line)
                    log(line.rstrip(), echo=not quiet)
                code = proc.wait()
            if code:
                STATE["error"] = f"run.py завершился с кодом {code}, подробности в data/refresh.log"
        except Exception as e:  # noqa: BLE001
            STATE["error"] = str(e)
            log("Ошибка: " + traceback.format_exc(limit=2), echo=not quiet)
        finally:
            PROC["current"] = None
            STATE.update(running=False, finished=time.time())
            if STATE["error"]:
                AUTO["last_error"] = STATE["error"]
            else:
                AUTO.update(last_ok=time.time(), last_error=None)
            if quiet:
                print(time.strftime("[%H:%M] ") + (f"Автообновление: ошибка — {STATE['error']}" if STATE["error"] else
                      f"Лента обновлена: {health().get('stories', '—')} историй, ИИ-сравнений: {health().get('ai_stories') or 0}"
                      + (f" ({health()['ai_status']})" if health().get("ai_status") else "")
                      + ("" if use_ai else " · новые запросы к ИИ — в следующем окне")), flush=True)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    return thread


def auto_refresh(every, ai_every, first_delay=5):
    """Тихое обновление каждые `every` минут, пока сервер запущен. Новые запросы к ИИ — не чаще `ai_every` минут."""
    AUTO.update(every=every, ai_every=ai_every, next=time.time() + first_delay)
    time.sleep(first_delay)
    last_ai = 0.0
    while True:
        start = time.time()
        use_ai = ai_every > 0 and start - last_ai >= ai_every * 60 - 30
        thread = refresh(use_ai=use_ai, quiet=True)
        if thread:
            thread.join()
            if use_ai and not STATE["error"]:
                last_ai = start
        AUTO["next"] = start + every * 60
        time.sleep(max(10, AUTO["next"] - time.time()))


def search(q, window):
    key = (q.lower().strip(), window)
    hit = SEARCH_CACHE.get(key)
    if hit and time.time() - hit[0] < 1800:
        return hit[1]
    doc = collector.collect(q, window, log=lambda m: None)
    res = analyzer.analyze(doc, min_sources=2)
    if ai.enabled():
        ai.enrich(res, top=5, log=print)
        res = analyzer.refresh_after_ai(res, doc)
    res["meta"]["search"] = q
    res["articles_found"] = len(doc["articles"])
    SEARCH_CACHE[key] = (time.time(), res)
    return res


def lan_client(host):
    """Только этот компьютер и устройства локальной сети (Wi-Fi, точка доступа)."""
    try:
        ip = ipaddress.ip_address(str(host).split("%")[0])
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_private or ip.is_link_local


def lan_addresses():
    found = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.168.255.255", 1))  # пакет не отправляется, ОС только выбирает сетевой интерфейс
            found.append(probe.getsockname()[0])
    except OSError:
        pass
    try:
        found += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    return [ip for ip in dict.fromkeys(found) if lan_client(ip) and not ip.startswith("127.")]


def health():
    """Без чтения всей ленты: время сборки и число историй из начала stories.json."""
    p = run.DATA / "stories.json"
    out = {"ok": True, "app": "qaznews-spectrum", "running": STATE["running"],
           "auto_every": AUTO["every"], "next_refresh": iso(AUTO["next"]) if AUTO["every"] else None,
           "last_refresh_error": AUTO["last_error"]}
    if not p.exists():
        return out | {"ok": False, "error": "нет данных — запустите обновление"}
    stat = p.stat()
    cached = HEALTH.get("key") == (stat.st_mtime_ns, stat.st_size)
    if not cached:
        meta = json.loads(p.read_text(encoding="utf-8")).get("meta", {})
        HEALTH.update(key=(stat.st_mtime_ns, stat.st_size),
                      meta={k: meta.get(k) for k in ("collected_at", "analyzed_at", "stories", "articles",
                                                      "ai_stories", "ai_status")})
    return out | HEALTH["meta"]


HEALTH = {}
SEEN = set()


def _console_text(raw):
    """Вывод PowerShell: UTF-8, а на старых системах — кодировка консоли (cp866 для кириллицы)."""
    for enc in ("utf-8", "oem", "cp866"):
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def windows_network_warning():
    """Windows блокирует входящие подключения в сети с профилем «Общедоступная» — предупреждаем об этом.
    Проверка необязательная: любая ошибка здесь не мешает серверу."""
    if os.name != "nt":
        return
    try:
        script = ("[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
                  "Get-NetConnectionProfile | ForEach-Object { $_.InterfaceAlias + '|' + $_.NetworkCategory }")
        result = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                                capture_output=True, timeout=8, creationflags=0x08000000)
        out = _console_text(result.stdout or b"")
        public = [line.split("|")[0].strip() for line in out.splitlines() if line.strip().endswith("|Public")]
    except Exception:  # noqa: BLE001
        return
    if public:
        print("ВНИМАНИЕ: сеть " + ", ".join(public) + " в профиле «Общедоступная» — Windows не пустит телефон к серверу.\n"
              "  Параметры → Сеть и Интернет → Wi‑Fi → свойства сети → «Частная сеть»,\n"
              "  или в PowerShell от администратора: Set-NetConnectionProfile -NetworkCategory Private", flush=True)


class Handler(SimpleHTTPRequestHandler):
    extensions_map = SimpleHTTPRequestHandler.extensions_map | {
        ".webmanifest": "application/manifest+json", ".js": "text/javascript",
    }

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(run.WEB), **kw)

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200, shared=False):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if shared:  # APK открывает интерфейс из своих файлов и читает готовые данные с ноутбука
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Private-Network", "true")
        if len(body) > 2048 and "gzip" in self.headers.get("Accept-Encoding", ""):
            body = gzip.compress(body, compresslevel=5)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _lan_only(self):
        ip = str(self.client_address[0])
        if lan_client(ip):
            if ip not in SEEN and not ip.startswith(("127.", "::1")):
                SEEN.add(ip)
                print(time.strftime("[%H:%M] ") + f"Устройство {ip} подключилось: {self.command} {self.path.split('?')[0]}", flush=True)
            return True
        if ip not in SEEN:
            SEEN.add(ip)
            print(time.strftime("[%H:%M] ") + f"Отклонён запрос с {ip}: адрес не из локальной сети (VPN на телефоне?)", flush=True)
        self.send_error(403, "Only local network clients are allowed")
        return False

    def do_OPTIONS(self):
        """Предварительный запрос браузера (CORS / Private Network Access) — разрешаем только чтение."""
        if not self._lan_only():
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def do_HEAD(self):
        if self._lan_only():
            super().do_HEAD()

    def do_GET(self):
        if not self._lan_only():
            return
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            self.path = "/app.html"
            return super().do_GET()
        if u.path == "/api/data":
            p = run.DATA / "stories.json"
            return self._json(json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"error": "нет данных — запустите обновление"}, shared=True)
        if u.path == "/api/health":
            return self._json(health(), shared=True)
        if u.path == "/api/status":
            return self._json({k: STATE[k] for k in ("running", "started", "finished", "error")} | {"log": STATE["log"][-30:], "ai": ai.enabled()})
        if u.path == "/api/search":
            q = (qs.get("q") or [""])[0].strip()
            if not q:
                return self._json({"error": "пустой запрос"}, 400)
            try:
                return self._json(search(q, (qs.get("w") or ["30d"])[0]))
            except Exception as e:  # noqa: BLE001
                return self._json({"error": str(e)}, 500)
        return super().do_GET()

    def do_POST(self):
        if not self._lan_only():
            return
        if self.path.startswith("/api/refresh"):
            return self._json({"started": refresh()})
        self._json({"error": "not found"}, 404)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--every", type=int, default=5, help="автообновление ленты, минут (0 — выкл.), по умолчанию 5")
    ap.add_argument("--ai-every", type=int, default=30, help="новые запросы к OpenRouter не чаще, минут (по умолчанию 30)")
    a = ap.parse_args()
    if a.every < 0 or a.ai_every < 0:
        ap.error("--every и --ai-every не могут быть отрицательными")
    if a.every:
        threading.Thread(target=auto_refresh, args=(a.every, a.ai_every), daemon=True).start()
    print(f"QazNews Spectrum: http://localhost:{a.port}   (ИИ: {'вкл, ' + ai.settings()['model'] if ai.enabled() else 'выкл — нет OPENROUTER_API_KEY'})")
    lan = lan_addresses()
    if lan:
        print("Адрес для приложения на телефоне: " + "  или  ".join(f"http://{ip}:{a.port}" for ip in lan))
    print("Доступ открыт только для этого компьютера и устройств локальной сети.")
    print("Когда телефон достучится до ноутбука, здесь появится строка «Устройство … подключилось».")
    threading.Thread(target=windows_network_warning, daemon=True).start()
    print(f"Автообновление: каждые {a.every} мин, новые запросы к ИИ — не чаще раза в {a.ai_every} мин" if a.every
          else "Автообновление выключено (--every 0)")
    try:
        ThreadingHTTPServer(("0.0.0.0", a.port), Handler).serve_forever()
    except KeyboardInterrupt:
        print("Сервер остановлен")
    finally:
        if PROC["current"] and PROC["current"].poll() is None:
            PROC["current"].terminate()


if __name__ == "__main__":
    main()
