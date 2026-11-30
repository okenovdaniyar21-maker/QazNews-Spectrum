#!/usr/bin/env python3
"""
Сборка Android APK для QazNews Spectrum без Android Studio, Gradle и SDK.

  python mobile/build_apk.py                 # dist/QazNews-Spectrum.apk
  python mobile/build_apk.py --server auto   # вшить адрес этого ноутбука в локальной сети
  python mobile/build_apk.py --server http://192.168.1.10:8000

Нужен только Python 3.10+. Приложение — нативная оболочка WebView. Она открывает
web/app.html в режиме приложения со встроенным снимком data/stories.json и скачивает
свежие истории с ноутбука через GET /api/data.

В APK попадают только: web/app.html (с данными), web/icon-192.png, web/icon-512.png.
Файл .env, ключ OpenRouter и остальные файлы проекта в сборку не входят. В конце
скрипт проверяет это по содержимому готового APK.
"""
import argparse
import hashlib
import json
import re
import secrets
import socket
import struct
import sys
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
PACKAGE = "kz.qaznews.spectrum"
ACTIVITY = PACKAGE + ".MainActivity"
APP_LABEL = "QazNews"
VERSION_CODE, VERSION_NAME = 5, "1.4"
MIN_SDK, TARGET_SDK = 24, 34
KEY_FILE = HERE / "signing-key.json"


# ───────────────────────── веб-часть ─────────────────────────

def build_index(server=""):
    """web/app.html в режиме приложения + вшитый снимок ленты."""
    html = (ROOT / "web" / "app.html").read_text(encoding="utf-8")
    stories = ROOT / "data" / "stories.json"
    data = json.loads(stories.read_text(encoding="utf-8")) if stories.exists() else None
    if data is not None and not isinstance(data.get("stories"), list):
        data = None
    # Google Fonts блокирует отрисовку без интернета: в приложении используются системные шрифты.
    html = re.sub(r'\s*<link rel="preconnect" href="https://fonts\.googleapis\.com">', "", html)
    html = re.sub(r'\s*<link href="https://fonts\.googleapis\.com/[^"]*" rel="stylesheet">', "", html)
    html = re.sub(r'\s*<link rel="manifest"[^>]*>', "", html)
    html = re.sub(r'\s*<link rel="apple-touch-icon"[^>]*>', "", html)
    app = {"version": VERSION_NAME, "server": server}
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    inject = f"window.__DATA__ = {payload};\nwindow.__APP__ = {json.dumps(app)};"
    if "window.__DATA__ = null;" not in html:
        raise SystemExit("В web/app.html не найден маркер window.__DATA__ = null;")
    return html.replace("window.__DATA__ = null;", inject, 1).encode("utf-8"), data


def detect_lan_ip():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.168.255.255", 1))  # пакет не отправляется
        return probe.getsockname()[0]


# ───────────────────────── RSA и сертификат ─────────────────────────

def _is_probable_prime(n, rounds=40):
    if n < 2:
        return False
    for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        if n % p == 0:
            return n == p
    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    for _ in range(rounds):
        x = pow(secrets.randbelow(n - 3) + 2, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits):
    while True:
        c = secrets.randbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if _is_probable_prime(c):
            return c


def generate_key(bits=2048):
    e = 65537
    while True:
        p, q = _prime(bits // 2), _prime(bits // 2)
        if p == q:
            continue
        phi = (p - 1) * (q - 1)
        if phi % e == 0:
            continue
        n = p * q
        if n.bit_length() != bits:
            continue
        return {"n": n, "e": e, "d": pow(e, -1, phi), "p": p, "q": q}


def rsa_sign_sha256(key, message):
    digest_info = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(message).digest()
    k = (key["n"].bit_length() + 7) // 8
    em = b"\x00\x01" + b"\xff" * (k - len(digest_info) - 3) + b"\x00" + digest_info
    return pow(int.from_bytes(em, "big"), key["d"], key["n"]).to_bytes(k, "big")


def _der(tag, body):
    n = len(body)
    if n < 0x80:
        size = bytes([n])
    else:
        raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
        size = bytes([0x80 | len(raw)]) + raw
    return bytes([tag]) + size + body


def _der_int(v):
    raw = v.to_bytes(max(1, (v.bit_length() + 8) // 8), "big")
    return _der(0x02, raw)


def _der_oid(oid):
    parts = [int(x) for x in oid.split(".")]
    out = bytes([40 * parts[0] + parts[1]])
    for p in parts[2:]:
        chunk = [p & 0x7F]
        p >>= 7
        while p:
            chunk.append(0x80 | (p & 0x7F))
            p >>= 7
        out += bytes(reversed(chunk))
    return _der(0x06, out)


def _seq(*items):
    return _der(0x30, b"".join(items))


def public_key_der(key):
    rsa = _seq(_der_int(key["n"]), _der_int(key["e"]))
    return _seq(_seq(_der_oid("1.2.840.113549.1.1.1"), b"\x05\x00"), _der(0x03, b"\x00" + rsa))


def certificate_der(key):
    sha256_rsa = _seq(_der_oid("1.2.840.113549.1.1.11"), b"\x05\x00")
    name = _seq(_der(0x31, _seq(_der_oid("2.5.4.3"), _der(0x0C, "QazNews Spectrum".encode()))),
                _der(0x31, _seq(_der_oid("2.5.4.6"), _der(0x13, b"KZ"))))
    validity = _seq(_der(0x17, b"261101000000Z"), _der(0x18, b"20560101000000Z"))
    serial = key["n"] % (1 << 63) | 1
    tbs = _seq(_der(0xA0, _der_int(2)), _der_int(serial), sha256_rsa, name, validity, name, public_key_der(key))
    return _seq(tbs, sha256_rsa, _der(0x03, b"\x00" + rsa_sign_sha256(key, tbs)))


def load_or_create_key():
    if KEY_FILE.exists():
        raw = json.loads(KEY_FILE.read_text(encoding="utf-8"))
        return {k: int(v) for k, v in raw.items()}
    print("Создаю ключ подписи mobile/signing-key.json (храните его: обновления APK подписываются им же)…")
    key = generate_key()
    KEY_FILE.write_text(json.dumps({k: str(v) for k, v in key.items()}, indent=1), encoding="utf-8")
    return key


# ───────────────────────── бинарный XML (AXML) ─────────────────────────

ANDROID_NS = "http://schemas.android.com/apk/res/android"
ATTR = {  # android.R.attr
    "theme": 0x01010000, "label": 0x01010001, "icon": 0x01010002, "name": 0x01010003,
    "exported": 0x01010010, "launchMode": 0x0101001D, "configChanges": 0x0101001F,
    "drawable": 0x01010199, "minSdkVersion": 0x0101020C, "versionCode": 0x0101021B,
    "versionName": 0x0101021C, "windowSoftInputMode": 0x0101022B, "targetSdkVersion": 0x01010270,
    "allowBackup": 0x01010280, "hardwareAccelerated": 0x010102D3, "usesCleartextTraffic": 0x010104EC,
}
T_REF, T_STRING, T_DEC, T_HEX, T_BOOL, T_COLOR = 0x01, 0x03, 0x10, 0x11, 0x12, 0x1C


def string_pool(strings):
    offsets, data = [], b""
    for s in strings:
        offsets.append(len(data))
        u = s.encode("utf-16-le")
        n = len(u) // 2
        if n >= 0x8000:
            raise ValueError("строка слишком длинная")
        data += struct.pack("<H", n) + u + b"\x00\x00"
    data += b"\x00" * (-len(data) % 4)
    header = 28
    strings_start = header + 4 * len(strings)
    size = strings_start + len(data)
    return struct.pack("<HHIIIIII", 0x0001, header, size, len(strings), 0, 0, strings_start, 0) + \
        b"".join(struct.pack("<I", o) for o in offsets) + data


def axml(root):
    """root: (tag, [(ns_or_None, name, (type, value))], [children])"""
    res_names, other = [], []

    def walk(node):
        tag, attrs, kids = node
        for ns, name, _ in attrs:
            if ns == ANDROID_NS:
                if name not in res_names:
                    res_names.append(name)
            elif name not in other:
                other.append(name)
        for _, _, (kind, value) in attrs:
            if kind == T_STRING and value not in other:
                other.append(value)
        if tag not in other:
            other.append(tag)
        for k in kids:
            walk(k)

    walk(root)
    res_names.sort(key=lambda n: ATTR[n])
    strings = res_names + [s for s in other if s not in res_names] + ["android", ANDROID_NS]
    idx = {s: i for i, s in enumerate(strings)}
    resmap = b"".join(struct.pack("<I", ATTR[n]) for n in res_names)
    chunks = [string_pool(strings), struct.pack("<HHI", 0x0180, 8, 8 + len(resmap)) + resmap]
    line = [1]
    NONE = 0xFFFFFFFF

    def node_header(kind, size):
        line[0] += 1
        return struct.pack("<HHIII", kind, 16, size, line[0], NONE)

    chunks.append(node_header(0x0100, 24) + struct.pack("<II", idx["android"], idx[ANDROID_NS]))

    def emit(node):
        tag, attrs, kids = node
        def sort_key(a):
            return (ATTR[a[1]] if a[0] == ANDROID_NS else 0, a[1])
        body = b""
        for ns, name, (kind, value) in sorted(attrs, key=sort_key):
            if kind == T_STRING:
                raw, data = idx[value], idx[value]
            elif kind == T_BOOL:
                raw, data = NONE, 0xFFFFFFFF if value else 0
            else:
                raw, data = NONE, value & 0xFFFFFFFF
            body += struct.pack("<IIIHBBI", idx[ns] if ns else NONE, idx[name], raw, 8, 0, kind, data)
        ext = struct.pack("<IIHHHHHH", NONE, idx[tag], 20, 20, len(attrs), 0, 0, 0)
        chunks.append(node_header(0x0102, 16 + len(ext) + len(body)) + ext + body)
        for k in kids:
            emit(k)
        chunks.append(node_header(0x0103, 24) + struct.pack("<II", NONE, idx[tag]))

    emit(root)
    chunks.append(node_header(0x0101, 24) + struct.pack("<II", idx["android"], idx[ANDROID_NS]))
    body = b"".join(chunks)
    return struct.pack("<HHI", 0x0003, 8, 8 + len(body)) + body


def A(name, kind, value):
    return (ANDROID_NS, name, (kind, value))


RES_COLOR_BG, RES_DRAWABLE_FG, RES_MIPMAP_ICON = 0x7F010000, 0x7F020000, 0x7F030000


def manifest_xml():
    activity = ("activity", [
        A("name", T_STRING, ACTIVITY), A("exported", T_BOOL, True), A("launchMode", T_DEC, 2),  # singleTask
        # orientation|screenSize|screenLayout|smallestScreenSize|keyboardHidden|keyboard|uiMode:
        # поворот и смена темы не перезагружают ленту
        A("configChanges", T_HEX, 0x80 | 0x400 | 0x100 | 0x800 | 0x20 | 0x10 | 0x200),
        A("windowSoftInputMode", T_HEX, 0x10),  # adjustResize
    ], [("intent-filter", [], [
        ("action", [A("name", T_STRING, "android.intent.action.MAIN")], []),
        ("category", [A("name", T_STRING, "android.intent.category.LAUNCHER")], []),
    ])])
    app = ("application", [
        A("label", T_STRING, APP_LABEL), A("icon", T_REF, RES_MIPMAP_ICON), A("allowBackup", T_BOOL, False),
        A("hardwareAccelerated", T_BOOL, True),
        # сервер на ноутбуке работает по http:// в локальной сети
        A("usesCleartextTraffic", T_BOOL, True),
    ], [activity])
    root = ("manifest", [
        (None, "package", (T_STRING, PACKAGE)),
        A("versionCode", T_DEC, VERSION_CODE), A("versionName", T_STRING, VERSION_NAME),
    ], [
        ("uses-sdk", [A("minSdkVersion", T_DEC, MIN_SDK), A("targetSdkVersion", T_DEC, TARGET_SDK)], []),
        ("uses-permission", [A("name", T_STRING, "android.permission.INTERNET")], []),
        ("uses-permission", [A("name", T_STRING, "android.permission.ACCESS_NETWORK_STATE")], []),
        ("uses-permission", [A("name", T_STRING, "android.permission.ACCESS_WIFI_STATE")], []),
        app,
    ])
    return axml(root)


def adaptive_icon_xml():
    return axml(("adaptive-icon", [], [
        ("background", [A("drawable", T_REF, RES_COLOR_BG)], []),
        ("foreground", [A("drawable", T_REF, RES_DRAWABLE_FG)], []),
    ]))


# ───────────────────────── resources.arsc ─────────────────────────

def res_config(density=0, sdk=0):
    cfg = bytearray(64)
    struct.pack_into("<I", cfg, 0, 64)
    struct.pack_into("<H", cfg, 14, density)
    struct.pack_into("<H", cfg, 24, sdk)
    return bytes(cfg)


def resources_arsc(paths):
    """Три ресурса: color/ic_bg, drawable/ic_fg, mipmap/ic_launcher (png + адаптивная иконка)."""
    values = [paths["fg"], paths["legacy"], paths["adaptive"]]
    vidx = {v: i for i, v in enumerate(values)}
    types = ["color", "drawable", "mipmap"]
    keys = ["ic_bg", "ic_fg", "ic_launcher"]
    # (type_id, key, [(config, (dataType, data))])
    table = [
        (1, "ic_bg", [(res_config(), (T_COLOR, 0xFF121212))]),
        (2, "ic_fg", [(res_config(density=0xFFFF, sdk=4), (T_STRING, vidx[paths["fg"]]))]),
        (3, "ic_launcher", [(res_config(density=640, sdk=4), (T_STRING, vidx[paths["legacy"]])),
                            (res_config(density=0xFFFE, sdk=26), (T_STRING, vidx[paths["adaptive"]]))]),
    ]
    type_pool, key_pool = string_pool(types), string_pool(keys)
    chunks = b""
    for type_id, key, variants in table:
        flags = 0 if len(variants) == 1 else (0x0100 | 0x0400)  # density | version
        chunks += struct.pack("<HHIBBHI", 0x0202, 16, 20, type_id, 0, 0, 1) + struct.pack("<I", flags)
        for cfg, (dtype, data) in variants:
            header = 20 + len(cfg)
            entries_start = header + 4
            entry = struct.pack("<HHI", 8, 0, keys.index(key)) + struct.pack("<HBBI", 8, 0, dtype, data)
            size = entries_start + len(entry)
            chunks += struct.pack("<HHIBBHII", 0x0201, header, size, type_id, 0, 0, 1, entries_start) + cfg + \
                struct.pack("<I", 0) + entry
    name = PACKAGE.encode("utf-16-le").ljust(256, b"\x00")
    pkg_header = 288
    type_off = pkg_header
    key_off = type_off + len(type_pool)
    pkg_size = pkg_header + len(type_pool) + len(key_pool) + len(chunks)
    package = struct.pack("<HHII", 0x0200, pkg_header, pkg_size, 0x7F) + name + \
        struct.pack("<IIIII", type_off, len(types), key_off, len(keys), 0) + type_pool + key_pool + chunks
    gpool = string_pool(values)
    total = 12 + len(gpool) + len(package)
    return struct.pack("<HHII", 0x0002, 12, total, 1) + gpool + package


# ───────────────────────── classes.dex ─────────────────────────
# Небольшой ассемблер Dalvik: два класса.
#   MainActivity — WebView с интерфейсом из assets; get() доступна странице как QazNative.get(id, url, timeout).
#   Fetch        — HTTP-запрос к ноутбуку в отдельном потоке (HttpURLConnection), ответ возвращается
#                  странице через window.__qnNative(id, "1<тело>" | "0<ошибка>").
# Нативные запросы не зависят от ограничений WebView на обращения к локальной сети и дают точный текст ошибки.

def uleb(v):
    out = b""
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out += bytes([b | 0x80])
        else:
            return out + bytes([b])


def mutf8(s):
    return uleb(len(s)) + s.encode("ascii") + b"\x00"


def shorty(ret, params):
    f = lambda t: t if t in ("V", "Z", "I", "J", "B", "S", "C", "F", "D") else "L"
    return f(ret) + "".join(f(p) for p in params)


MAIN = "L" + ACTIVITY.replace(".", "/") + ";"
FETCH = "L" + PACKAGE.replace(".", "/") + "/Fetch;"
ACT, WV, WS, WIN = "Landroid/app/Activity;", "Landroid/webkit/WebView;", "Landroid/webkit/WebSettings;", "Landroid/view/Window;"
COLOR_DRAWABLE = "Landroid/graphics/drawable/ColorDrawable;"
START_URL = "file:///android_asset/index.html?net="
STR, OBJ, SB, ENUM = "Ljava/lang/String;", "Ljava/lang/Object;", "Ljava/lang/StringBuilder;", "Ljava/util/Enumeration;"
NETIF, INET = "Ljava/net/NetworkInterface;", "Ljava/net/InetAddress;"
URLC, HTTPC, BAOS, INS = "Ljava/net/URLConnection;", "Ljava/net/HttpURLConnection;", "Ljava/io/ByteArrayOutputStream;", "Ljava/io/InputStream;"
JS_INTERFACE = "Landroid/webkit/JavascriptInterface;"
INET4, THROW, LIST = "Ljava/net/Inet4Address;", "Ljava/lang/Throwable;", "Ljava/util/List;"
CM, NETWORK, LP, LINKADDR = ("Landroid/net/ConnectivityManager;", "Landroid/net/Network;",
                             "Landroid/net/LinkProperties;", "Landroid/net/LinkAddress;")
WIFI, DHCP = "Landroid/net/wifi/WifiManager;", "Landroid/net/DhcpInfo;"


def M(cls, name, ret, *params):
    return ("m", cls, name, ret, tuple(params))


def F(cls, name, typ):
    return ("f", cls, name, typ)


W = F(MAIN, "w", WV)
FA, FID, FURL, FJS, FT, FSTAGE = (F(FETCH, "a", MAIN), F(FETCH, "id", STR), F(FETCH, "url", STR),
                                  F(FETCH, "js", STR), F(FETCH, "t", "I"), F(FETCH, "stage", "I"))
BG, BAR = 0xFF121212, 0xFF0C0C0C
APPEND = M(SB, "append", SB, STR)

ON_CREATE = [  # registers=5: v0 v1 v2 + this=v3, Bundle=v4
    ("invoke-super", [3, 4], M(ACT, "onCreate", "V", "Landroid/os/Bundle;")),
    ("const/4", 0, 1),
    ("invoke-virtual", [3, 0], M(ACT, "requestWindowFeature", "Z", "I")),  # FEATURE_NO_TITLE
    ("invoke-virtual", [3], M(ACT, "getWindow", WIN)),
    ("move-result-object", 0),
    ("const", 1, BG),
    ("invoke-virtual", [0, 1], M(WIN, "setStatusBarColor", "V", "I")),
    ("new-instance", 2, COLOR_DRAWABLE),
    ("invoke-direct", [2, 1], M(COLOR_DRAWABLE, "<init>", "V", "I")),
    ("invoke-virtual", [0, 2], M(WIN, "setBackgroundDrawable", "V", "Landroid/graphics/drawable/Drawable;")),
    ("const", 2, BAR),
    ("invoke-virtual", [0, 2], M(WIN, "setNavigationBarColor", "V", "I")),
    ("const/4", 0, 1),
    ("invoke-static", [0], M(WV, "setWebContentsDebuggingEnabled", "V", "Z")),
    ("new-instance", 0, WV),
    ("invoke-direct", [0, 3], M(WV, "<init>", "V", "Landroid/content/Context;")),
    ("iput-object", 0, 3, W),
    ("invoke-virtual", [0, 1], M(WV, "setBackgroundColor", "V", "I")),
    ("invoke-virtual", [0], M(WV, "getSettings", WS)),
    ("move-result-object", 1),
    ("const/4", 2, 1),
    ("invoke-virtual", [1, 2], M(WS, "setJavaScriptEnabled", "V", "Z")),
    ("invoke-virtual", [1, 2], M(WS, "setDomStorageEnabled", "V", "Z")),
    ("invoke-virtual", [1, 2], M(WS, "setAllowUniversalAccessFromFileURLs", "V", "Z")),
    ("const-string", 1, "QazNative"),
    ("invoke-virtual", [0, 3, 1], M(WV, "addJavascriptInterface", "V", OBJ, STR)),
    ("invoke-virtual", [3, 0], M(ACT, "setContentView", "V", "Landroid/view/View;")),
    ("invoke-direct", [3], M(MAIN, "startUrl", STR)),
    ("move-result-object", 1),
    ("invoke-virtual", [0, 1], M(WV, "loadUrl", "V", STR)),
    ("return-void",),
]

ON_BACK = [  # registers=3: v0 v1 + this=v2. «Назад»: сначала история WebView, потом выход.
    ("iget-object", 0, 2, W),
    ("if-eqz", 0, "super"),
    ("invoke-virtual", [0], M(WV, "canGoBack", "Z")),
    ("move-result", 1),
    ("if-eqz", 1, "super"),
    ("invoke-virtual", [0], M(WV, "goBack", "V")),
    ("return-void",),
    ("label", "super"),
    ("invoke-super", [2], M(ACT, "onBackPressed", "V")),
    ("return-void",),
]

# Адрес страницы с IPv4-адресами телефона: ...index.html?net=192.168.1.23,192.168.43.1,
START = [  # registers=6: v0 StringBuilder, v1..v4, this=v5
    ("new-instance", 0, SB),
    ("const-string", 1, START_URL),
    ("invoke-direct", [0, 1], M(SB, "<init>", "V", STR)),
    ("label", "try_start"),
    ("invoke-static", [], M(NETIF, "getNetworkInterfaces", ENUM)),
    ("move-result-object", 1),
    ("if-eqz", 1, "done"),
    ("label", "outer"),
    ("invoke-interface", [1], M(ENUM, "hasMoreElements", "Z")),
    ("move-result", 2),
    ("if-eqz", 2, "done"),
    ("invoke-interface", [1], M(ENUM, "nextElement", OBJ)),
    ("move-result-object", 2),
    ("check-cast", 2, NETIF),
    ("invoke-virtual", [2], M(NETIF, "getInetAddresses", ENUM)),
    ("move-result-object", 2),
    ("label", "inner"),
    ("invoke-interface", [2], M(ENUM, "hasMoreElements", "Z")),
    ("move-result", 3),
    ("if-eqz", 3, "outer"),
    ("invoke-interface", [2], M(ENUM, "nextElement", OBJ)),
    ("move-result-object", 3),
    ("instance-of", 4, 3, "Ljava/net/Inet4Address;"),
    ("if-eqz", 4, "inner"),
    ("check-cast", 3, INET),
    ("invoke-virtual", [3], M(INET, "getHostAddress", STR)),
    ("move-result-object", 3),
    ("invoke-virtual", [0, 3], APPEND),
    ("const-string", 3, ","),
    ("invoke-virtual", [0, 3], APPEND),
    ("goto", "inner"),
    ("label", "try_end"),
    ("label", "done"),
    ("invoke-virtual", [0], M(SB, "toString", STR)),
    ("move-result-object", 1),
    ("return-object", 1),
    ("label", "handler"),  # любая ошибка → то, что успели собрать
    ("goto", "done"),
]

GET = [  # @JavascriptInterface get(String id, String url, int timeoutMs); registers=6: v0 v1, this=v2, id=v3, url=v4, t=v5
    ("new-instance", 0, FETCH),
    ("invoke-direct", [0], M(FETCH, "<init>", "V")),
    ("iput-object", 2, 0, FA),
    ("iput-object", 3, 0, FID),
    ("iput-object", 4, 0, FURL),
    ("iput", 5, 0, FT),
    ("new-instance", 1, "Ljava/lang/Thread;"),
    ("invoke-direct", [1, 0], M("Ljava/lang/Thread;", "<init>", "V", "Ljava/lang/Runnable;")),
    ("invoke-virtual", [1], M("Ljava/lang/Thread;", "start", "V")),
    ("return-void",),
]

def _append(reg_sb, reg_tmp, text):
    return [("const-string", reg_tmp, text), ("invoke-virtual", [reg_sb, reg_tmp], APPEND)]


def _error(tag):  # обработчик catch-all: дописать «tag:ИмяИсключения: текст,»
    return ([("move-exception", 1)] + _append(0, 2, tag) +
            [("invoke-virtual", [1], M(THROW, "toString", STR)), ("move-result-object", 1),
             ("invoke-virtual", [0, 1], APPEND)] + _append(0, 2, ","))


# @JavascriptInterface String net(): адреса телефона тремя способами, каждый в своём try.
#   ni:<ip>  — NetworkInterface (Wi‑Fi, точка доступа телефона, USB);
#   cm:<ip>  — ConnectivityManager: адреса всех подключённых сетей;
#   wip:<int>,gw:<int> — Wi‑Fi DHCP: адрес телефона и шлюза (у хот-спота ноутбука шлюз = ноутбук).
NET = ([  # registers=11: v0 StringBuilder, v1..v9 рабочие, this=v10
    ("new-instance", 0, SB),
    ("invoke-direct", [0], M(SB, "<init>", "V")),
    ("label", "a_start"),
    ("invoke-static", [], M(NETIF, "getNetworkInterfaces", ENUM)),
    ("move-result-object", 1),
    ("if-eqz", 1, "b_begin"),
    ("label", "a_outer"),
    ("invoke-interface", [1], M(ENUM, "hasMoreElements", "Z")),
    ("move-result", 2),
    ("if-eqz", 2, "b_begin"),
    ("invoke-interface", [1], M(ENUM, "nextElement", OBJ)),
    ("move-result-object", 2),
    ("check-cast", 2, NETIF),
    ("invoke-virtual", [2], M(NETIF, "getInetAddresses", ENUM)),
    ("move-result-object", 2),
    ("label", "a_inner"),
    ("invoke-interface", [2], M(ENUM, "hasMoreElements", "Z")),
    ("move-result", 3),
    ("if-eqz", 3, "a_outer"),
    ("invoke-interface", [2], M(ENUM, "nextElement", OBJ)),
    ("move-result-object", 3),
    ("instance-of", 4, 3, INET4),
    ("if-eqz", 4, "a_inner"),
    ("check-cast", 3, INET),
    ("invoke-virtual", [3], M(INET, "getHostAddress", STR)),
    ("move-result-object", 3)] + _append(0, 4, "ni:") + [
    ("invoke-virtual", [0, 3], APPEND)] + _append(0, 4, ",") + [
    ("goto", "a_inner"),
    ("label", "a_end"),
    ("label", "a_handler")] + _error("nierr:") + [
    ("label", "b_begin"),
    ("label", "b_start"),
    ("const-string", 1, "connectivity"),
    ("invoke-virtual", [10, 1], M(ACT, "getSystemService", OBJ, STR)),
    ("move-result-object", 1),
    ("check-cast", 1, CM),
    ("invoke-virtual", [1], M(CM, "getAllNetworks", "[" + NETWORK)),
    ("move-result-object", 2),
    ("array-length", 3, 2),
    ("const/4", 4, 0),
    ("label", "b_outer"),
    ("if-ge", 4, 3, "c_begin"),
    ("aget-object", 5, 2, 4),
    ("invoke-virtual", [1, 5], M(CM, "getLinkProperties", LP, NETWORK)),
    ("move-result-object", 5),
    ("if-eqz", 5, "b_next"),
    ("invoke-virtual", [5], M(LP, "getLinkAddresses", LIST)),
    ("move-result-object", 5),
    ("invoke-interface", [5], M(LIST, "size", "I")),
    ("move-result", 6),
    ("const/4", 7, 0),
    ("label", "b_inner"),
    ("if-ge", 7, 6, "b_next"),
    ("invoke-interface", [5, 7], M(LIST, "get", OBJ, "I")),
    ("move-result-object", 8),
    ("add-int/lit8", 7, 7, 1),
    ("check-cast", 8, LINKADDR),
    ("invoke-virtual", [8], M(LINKADDR, "getAddress", INET)),
    ("move-result-object", 8),
    ("instance-of", 9, 8, INET4),
    ("if-eqz", 9, "b_inner"),
    ("invoke-virtual", [8], M(INET, "getHostAddress", STR)),
    ("move-result-object", 8)] + _append(0, 9, "cm:") + [
    ("invoke-virtual", [0, 8], APPEND)] + _append(0, 9, ",") + [
    ("goto", "b_inner"),
    ("label", "b_next"),
    ("add-int/lit8", 4, 4, 1),
    ("goto", "b_outer"),
    ("label", "b_end"),
    ("label", "b_handler")] + _error("cmerr:") + [
    ("label", "c_begin"),
    ("label", "c_start"),
    ("const-string", 1, "wifi"),
    ("invoke-virtual", [10, 1], M(ACT, "getSystemService", OBJ, STR)),
    ("move-result-object", 1),
    ("check-cast", 1, WIFI),
    ("invoke-virtual", [1], M(WIFI, "getDhcpInfo", DHCP)),
    ("move-result-object", 1)] + _append(0, 2, "wip:") + [
    ("iget", 2, 1, F(DHCP, "ipAddress", "I")),
    ("invoke-virtual", [0, 2], M(SB, "append", SB, "I"))] + _append(0, 2, ",gw:") + [
    ("iget", 2, 1, F(DHCP, "gateway", "I")),
    ("invoke-virtual", [0, 2], M(SB, "append", SB, "I"))] + _append(0, 2, ",") + [
    ("label", "c_end"),
    ("goto", "done"),
    ("label", "c_handler")] + _error("wferr:") + [
    ("label", "done"),
    ("invoke-virtual", [0], M(SB, "toString", STR)),
    ("move-result-object", 1),
    ("return-object", 1),
])

OBJECT_INIT = [("invoke-direct", [0], M(OBJ, "<init>", "V")), ("return-void",)]

# Fetch.run(): stage 0 — в рабочем потоке: запрос и чтение ответа; stage 1 — в потоке интерфейса: передать странице.
RUN = [  # registers=9: v0..v7, this=v8
    ("iget", 0, 8, FSTAGE),
    ("if-eqz", 0, "work"),
    ("iget-object", 0, 8, FA),
    ("iget-object", 0, 0, W),
    ("iget-object", 1, 8, FJS),
    ("const/4", 2, 0),
    ("invoke-virtual", [0, 1, 2], M(WV, "evaluateJavascript", "V", STR, "Landroid/webkit/ValueCallback;")),
    ("return-void",),
    ("label", "work"),
    ("label", "try_start"),
    ("new-instance", 0, "Ljava/net/URL;"),
    ("iget-object", 1, 8, FURL),
    ("invoke-direct", [0, 1], M("Ljava/net/URL;", "<init>", "V", STR)),
    ("invoke-virtual", [0], M("Ljava/net/URL;", "openConnection", URLC)),
    ("move-result-object", 0),
    ("check-cast", 0, HTTPC),
    ("iget", 1, 8, FT),
    ("invoke-virtual", [0, 1], M(URLC, "setConnectTimeout", "V", "I")),
    ("invoke-virtual", [0, 1], M(URLC, "setReadTimeout", "V", "I")),
    ("const/4", 1, 0),
    ("invoke-virtual", [0, 1], M(URLC, "setUseCaches", "V", "Z")),
    ("invoke-virtual", [0], M(URLC, "getInputStream", INS)),
    ("move-result-object", 1),
    ("new-instance", 2, BAOS),
    ("invoke-direct", [2], M(BAOS, "<init>", "V")),
    ("const/16", 3, 16384),
    ("new-array", 3, 3, "[B"),
    ("label", "loop"),
    ("invoke-virtual", [1, 3], M(INS, "read", "I", "[B")),
    ("move-result", 4),
    ("if-ltz", 4, "eof"),
    ("const/4", 5, 0),
    ("invoke-virtual", [2, 3, 5, 4], M(BAOS, "write", "V", "[B", "I", "I")),
    ("goto", "loop"),
    ("label", "eof"),
    ("invoke-virtual", [1], M(INS, "close", "V")),
    ("const-string", 1, "UTF-8"),
    ("invoke-virtual", [2, 1], M(BAOS, "toString", STR, STR)),
    ("move-result-object", 1),
    ("new-instance", 2, SB),
    ("const-string", 3, "1"),
    ("invoke-direct", [2, 3], M(SB, "<init>", "V", STR)),
    ("invoke-virtual", [2, 1], APPEND),
    ("invoke-virtual", [2], M(SB, "toString", STR)),
    ("move-result-object", 7),
    ("goto", "deliver"),
    ("label", "try_end"),
    ("label", "handler"),
    ("move-exception", 0),
    ("new-instance", 2, SB),
    ("const-string", 3, "0"),
    ("invoke-direct", [2, 3], M(SB, "<init>", "V", STR)),
    ("invoke-virtual", [0], M("Ljava/lang/Throwable;", "toString", STR)),
    ("move-result-object", 0),
    ("invoke-virtual", [2, 0], APPEND),
    ("invoke-virtual", [2], M(SB, "toString", STR)),
    ("move-result-object", 7),
    ("label", "deliver"),
    ("new-instance", 2, SB),
    ("const-string", 3, "window.__qnNative("),
    ("invoke-direct", [2, 3], M(SB, "<init>", "V", STR)),
    ("iget-object", 3, 8, FID),
    ("invoke-static", [3], M("Lorg/json/JSONObject;", "quote", STR, STR)),
    ("move-result-object", 3),
    ("invoke-virtual", [2, 3], APPEND),
    ("const-string", 3, ","),
    ("invoke-virtual", [2, 3], APPEND),
    ("invoke-static", [7], M("Lorg/json/JSONObject;", "quote", STR, STR)),
    ("move-result-object", 3),
    ("invoke-virtual", [2, 3], APPEND),
    ("const-string", 3, ")"),
    ("invoke-virtual", [2, 3], APPEND),
    ("invoke-virtual", [2], M(SB, "toString", STR)),
    ("move-result-object", 3),
    ("iput-object", 3, 8, FJS),
    ("const/4", 3, 1),
    ("iput", 3, 8, FSTAGE),
    ("iget-object", 0, 8, FA),
    ("iget-object", 0, 0, W),
    ("invoke-virtual", [0, 8], M("Landroid/view/View;", "post", "Z", "Ljava/lang/Runnable;")),
    ("return-void",),
]

# Классы: методы (имя → сигнатура, флаги доступа, прямой?, (registers, ins, outs, код), catch-all, аннотации)
PUBLIC, PRIVATE, CONSTRUCTOR = 0x1, 0x2, 0x10000
CLASSES = [
    {"name": MAIN, "super": ACT, "interfaces": [], "fields": [(W, PUBLIC)], "methods": {
        "<init>": (("V", ()), PUBLIC | CONSTRUCTOR, True, (1, 1, 1, [("invoke-direct", [0], M(ACT, "<init>", "V")), ("return-void",)]), None, []),
        "startUrl": ((STR, ()), PRIVATE, True, (6, 1, 2, START), [("try_start", "try_end", "handler")], []),
        "net": ((STR, ()), PUBLIC, False, (11, 1, 3, NET),
                [("a_start", "a_end", "a_handler"), ("b_start", "b_end", "b_handler"), ("c_start", "c_end", "c_handler")],
                [JS_INTERFACE]),
        "onCreate": (("V", ("Landroid/os/Bundle;",)), PUBLIC, False, (5, 2, 3, ON_CREATE), None, []),
        "onBackPressed": (("V", ()), PUBLIC, False, (3, 1, 1, ON_BACK), None, []),
        "get": (("V", (STR, STR, "I")), PUBLIC, False, (6, 4, 2, GET), None, [JS_INTERFACE]),
    }},
    {"name": FETCH, "super": OBJ, "interfaces": ["Ljava/lang/Runnable;"],
     "fields": [(f, PUBLIC) for f in (FA, FID, FURL, FJS, FT, FSTAGE)], "methods": {
        "<init>": (("V", ()), PUBLIC | CONSTRUCTOR, True, (1, 1, 1, OBJECT_INIT), None, []),
        "run": (("V", ()), PUBLIC, False, (9, 1, 4, RUN), [("try_start", "try_end", "handler")], []),
    }},
]

OPS = {"invoke-virtual": 0x6E, "invoke-super": 0x6F, "invoke-direct": 0x70, "invoke-static": 0x71, "invoke-interface": 0x72}
INSN_UNITS = {"return-void": 1, "const/4": 1, "move-result": 1, "move-result-object": 1, "move-exception": 1,
              "const": 3, "const/16": 2, "const-string": 2, "new-instance": 2, "new-array": 2, "iget-object": 2,
              "iput-object": 2, "iget": 2, "iput": 2, "if-eqz": 2, "if-ltz": 2, "label": 0, "check-cast": 2,
              "instance-of": 2, "goto": 2, "return-object": 1, "array-length": 1, "aget-object": 2,
              "if-ge": 2, "add-int/lit8": 2}
FIELD_OPS = {"iget": 0x52, "iget-object": 0x54, "iput": 0x59, "iput-object": 0x5B}


def build_dex():
    strings, types, protos, fields, methods = set(), set(), set(), set(), set()

    def add_type(t):
        types.add(t)
        strings.add(t)

    def add_proto(ret, params):
        protos.add((ret, params))
        strings.add(shorty(ret, params))
        add_type(ret)
        for p in params:
            add_type(p)

    def add_method(cls, name, ret, params):
        methods.add((cls, name, (ret, params)))
        add_type(cls)
        strings.add(name)
        add_proto(ret, params)

    def add_field(f):
        fields.add((f[1], f[2], f[3]))
        add_type(f[1])
        add_type(f[3])
        strings.add(f[2])

    for c in CLASSES:
        add_type(c["name"])
        add_type(c["super"])
        for t in c["interfaces"]:
            add_type(t)
        for f, _ in c["fields"]:
            add_field(f)
        for name, (sig, _, _, code, _, annotations) in c["methods"].items():
            add_method(c["name"], name, *sig)
            for a in annotations:
                add_type(a)
            for ins in code[3]:
                for op in ins[1:]:
                    if isinstance(op, tuple) and op and op[0] == "m":
                        add_method(op[1], op[2], op[3], op[4])
                    if isinstance(op, tuple) and op and op[0] == "f":
                        add_field(op)
                if ins[0] == "const-string":
                    strings.add(ins[2])
                if ins[0] in ("new-instance", "check-cast"):
                    add_type(ins[2])
                if ins[0] in ("instance-of", "new-array"):
                    add_type(ins[3])

    S = sorted(strings, key=lambda s: s.encode("utf-16-be"))
    si = {s: i for i, s in enumerate(S)}
    T = sorted(types, key=lambda t: si[t])
    ti = {t: i for i, t in enumerate(T)}
    P = sorted(protos, key=lambda p: (ti[p[0]], [ti[x] for x in p[1]]))
    pi = {p: i for i, p in enumerate(P)}
    Fs = sorted(fields, key=lambda f: (ti[f[0]], si[f[1]], ti[f[2]]))
    fi = {f: i for i, f in enumerate(Fs)}
    MS = sorted(methods, key=lambda m: (ti[m[0]], si[m[1]], pi[m[2]]))
    mi = {m: i for i, m in enumerate(MS)}

    def assemble(insns, registers, labels):
        pc = 0
        for ins in insns:
            if ins[0] == "label":
                labels[ins[1]] = pc
            pc += 3 if ins[0] in OPS else INSN_UNITS[ins[0]]
        units, pc = [], 0
        for ins in insns:
            op = ins[0]
            if op == "label":
                continue
            regs = [x for x in ins[1:] if isinstance(x, int)] if op not in OPS and op not in ("const", "const/16", "const/4") else []
            if op in OPS:
                regs, m = ins[1], ins[2]
                assert len(regs) <= 4 and all(0 <= r < registers and r < 16 for r in regs), ins
                r = regs + [0] * (4 - len(regs))
                units += [OPS[op] | (len(regs) << 12), mi[(m[1], m[2], (m[3], m[4]))],
                          r[0] | (r[1] << 4) | (r[2] << 8) | (r[3] << 12)]
            elif op == "return-void":
                units += [0x000E]
            elif op == "const/4":
                assert ins[1] < 16 and -8 <= ins[2] < 8
                units += [0x12 | (ins[1] << 8) | ((ins[2] & 0xF) << 12)]
            elif op == "const/16":
                assert -32768 <= ins[2] < 32768
                units += [0x13 | (ins[1] << 8), ins[2] & 0xFFFF]
            elif op in ("move-result", "move-result-object", "move-exception", "return-object"):
                code = {"move-result": 0x0A, "move-result-object": 0x0C, "move-exception": 0x0D, "return-object": 0x11}[op]
                units += [code | (ins[1] << 8)]
            elif op == "const":
                v = ins[2] & 0xFFFFFFFF
                units += [0x14 | (ins[1] << 8), v & 0xFFFF, v >> 16]
            elif op == "const-string":
                units += [0x1A | (ins[1] << 8), si[ins[2]]]
            elif op == "new-instance":
                units += [0x22 | (ins[1] << 8), ti[ins[2]]]
            elif op in FIELD_OPS:
                f = ins[3]
                assert ins[1] < 16 and ins[2] < 16
                units += [FIELD_OPS[op] | (ins[1] << 8) | (ins[2] << 12), fi[(f[1], f[2], f[3])]]
            elif op in ("if-eqz", "if-ltz"):
                units += [(0x38 if op == "if-eqz" else 0x3A) | (ins[1] << 8), (labels[ins[2]] - pc) & 0xFFFF]
            elif op == "check-cast":
                units += [0x1F | (ins[1] << 8), ti[ins[2]]]
            elif op == "instance-of":
                units += [0x20 | (ins[1] << 8) | (ins[2] << 12), ti[ins[3]]]
            elif op == "array-length":
                assert ins[1] < 16 and ins[2] < 16
                units += [0x21 | (ins[1] << 8) | (ins[2] << 12)]
            elif op == "aget-object":
                units += [0x46 | (ins[1] << 8), ins[2] | (ins[3] << 8)]
            elif op == "if-ge":
                assert ins[1] < 16 and ins[2] < 16
                units += [0x35 | (ins[1] << 8) | (ins[2] << 12), (labels[ins[3]] - pc) & 0xFFFF]
            elif op == "add-int/lit8":
                assert -128 <= ins[3] < 128
                units += [0xD8 | (ins[1] << 8), ins[2] | ((ins[3] & 0xFF) << 8)]
            elif op == "new-array":
                units += [0x23 | (ins[1] << 8) | (ins[2] << 12), ti[ins[3]]]
            elif op == "goto":  # goto/16
                delta = labels[ins[1]] - pc
                assert delta != 0
                units += [0x29, delta & 0xFFFF]
            else:
                raise ValueError(op)
            assert all(0 <= r < registers for r in regs), ins
            pc = len(units)
        return units

    header_size = 0x70
    off = header_size
    string_ids_off = off; off += 4 * len(S)
    type_ids_off = off; off += 4 * len(T)
    proto_ids_off = off; off += 12 * len(P)
    field_ids_off = off; off += 8 * len(Fs)
    method_ids_off = off; off += 8 * len(MS)
    class_defs_off = off; off += 32 * len(CLASSES)
    data_off = off

    data = bytearray()

    def pos():
        return data_off + len(data)

    def align(n):
        while pos() % n:
            data.append(0)

    # code items
    code_offs = {}
    for c in CLASSES:
        for name, (sig, acc, direct, (regs, ins_n, outs, insns), tries, _) in c["methods"].items():
            labels = {}
            units = assemble(insns, regs, labels)
            align(4)
            code_offs[(c["name"], name)] = pos()
            data += struct.pack("<HHHHII", regs, ins_n, outs, len(tries) if tries else 0, 0, len(units))
            data += b"".join(struct.pack("<H", u) for u in units)
            if tries:
                if len(units) % 2:
                    data += b"\x00\x00"
                # try_item'ы + список обработчиков: у каждого блока свой catch-all (size=0 в sleb128)
                handlers, items = uleb(len(tries)), b""
                for start, end, handler in tries:
                    items += struct.pack("<IHH", labels[start], labels[end] - labels[start], len(handlers))
                    handlers += b"\x00" + uleb(labels[handler])
                data += items + handlers
    first_code = min(code_offs.values())
    # type lists (параметры и интерфейсы)
    lists = sorted({p[1] for p in P if p[1]} | {tuple(c["interfaces"]) for c in CLASSES if c["interfaces"]},
                   key=lambda l: [ti[t] for t in l])
    tl_off, first_tl = {}, None
    for l in lists:
        align(4)
        tl_off[l] = pos()
        first_tl = first_tl or pos()
        data += struct.pack("<I", len(l)) + b"".join(struct.pack("<H", ti[t]) for t in l)
    # string data
    str_off, string_data_start = {}, pos()
    for s in S:
        str_off[s] = pos()
        data += mutf8(s)
    # аннотации: @JavascriptInterface (RUNTIME) на get()
    annotated = [(c, name, a) for c in CLASSES for name, m in c["methods"].items() for a in m[5]]
    ann_item_off, ann_set_off, ann_dir_off = {}, {}, {}
    first_item = first_set = first_dir = None
    for _, _, a in annotated:
        if a not in ann_item_off:
            ann_item_off[a] = pos()
            first_item = first_item or pos()
            data += b"\x01" + uleb(ti[a]) + uleb(0)
    for c, name, a in annotated:
        align(4)
        key = (c["name"], name)
        ann_set_off[key] = pos()
        first_set = first_set or pos()
        data += struct.pack("<II", 1, ann_item_off[a])
    for c in CLASSES:
        marked = sorted((mi[(c["name"], n, m[0])], ann_set_off[(c["name"], n)]) for n, m in c["methods"].items() if m[5])
        if marked:
            align(4)
            ann_dir_off[c["name"]] = pos()
            first_dir = first_dir or pos()
            data += struct.pack("<IIII", 0, 0, len(marked), 0) + b"".join(struct.pack("<II", i, o) for i, o in marked)
    # class data
    class_data_off, first_cd = {}, pos()
    for c in CLASSES:
        class_data_off[c["name"]] = pos()
        direct = {n: m for n, m in c["methods"].items() if m[2]}
        virtual = {n: m for n, m in c["methods"].items() if not m[2]}
        cd = uleb(0) + uleb(len(c["fields"])) + uleb(len(direct)) + uleb(len(virtual))
        prev = 0
        for idx, acc in sorted((fi[(f[1], f[2], f[3])], acc) for f, acc in c["fields"]):
            cd += uleb(idx - prev) + uleb(acc)
            prev = idx
        for group in (direct, virtual):
            prev = 0
            for idx, n in sorted((mi[(c["name"], n, m[0])], n) for n, m in group.items()):
                cd += uleb(idx - prev) + uleb(group[n][1]) + uleb(code_offs[(c["name"], n)])
                prev = idx
        data += cd
    # map list
    align(4)
    map_off = pos()
    items = [(0x0000, 1, 0), (0x0001, len(S), string_ids_off), (0x0002, len(T), type_ids_off),
             (0x0003, len(P), proto_ids_off), (0x0004, len(Fs), field_ids_off), (0x0005, len(MS), method_ids_off),
             (0x0006, len(CLASSES), class_defs_off), (0x2001, len(code_offs), first_code),
             (0x1001, len(tl_off), first_tl), (0x2002, len(S), string_data_start),
             (0x2004, len(ann_item_off), first_item), (0x1003, len(ann_set_off), first_set),
             (0x2006, len(ann_dir_off), first_dir), (0x2000, len(CLASSES), first_cd), (0x1000, 1, map_off)]
    items = sorted((x for x in items if x[1]), key=lambda x: x[2])
    data += struct.pack("<I", len(items)) + b"".join(struct.pack("<HHII", t, 0, n, o) for t, n, o in items)
    while len(data) % 4:
        data.append(0)

    body = bytearray()
    body += b"".join(struct.pack("<I", str_off[s]) for s in S)
    body += b"".join(struct.pack("<I", si[t]) for t in T)
    body += b"".join(struct.pack("<III", si[shorty(*p)], ti[p[0]], tl_off.get(p[1], 0)) for p in P)
    body += b"".join(struct.pack("<HHI", ti[f[0]], ti[f[2]], si[f[1]]) for f in Fs)
    body += b"".join(struct.pack("<HHI", ti[m[0]], pi[m[2]], si[m[1]]) for m in MS)
    for c in CLASSES:
        body += struct.pack("<IIIIIIII", ti[c["name"]], 0x1, ti[c["super"]],
                            tl_off[tuple(c["interfaces"])] if c["interfaces"] else 0, 0xFFFFFFFF,
                            ann_dir_off.get(c["name"], 0), class_data_off[c["name"]], 0)
    assert header_size + len(body) == data_off
    file_size = data_off + len(data)
    header = bytearray(b"dex\n035\x00" + b"\x00" * (header_size - 8))
    struct.pack_into("<" + "I" * 20, header, 32, file_size, header_size, 0x12345678, 0, 0, map_off,
                     len(S), string_ids_off, len(T), type_ids_off, len(P), proto_ids_off, len(Fs), field_ids_off,
                     len(MS), method_ids_off, len(CLASSES), class_defs_off, len(data), data_off)
    dex = header + body + data
    dex[12:32] = hashlib.sha1(dex[32:]).digest()
    dex[8:12] = struct.pack("<I", zlib.adler32(bytes(dex[12:])))
    return bytes(dex)


# ───────────────────────── ZIP и подпись APK v2 ─────────────────────────

DOS_TIME, DOS_DATE = 0, ((2026 - 1980) << 9) | (11 << 5) | 28


def build_zip(entries):
    """entries: [(name, bytes, compress)]. Несжатые файлы выровнены на 4 байта (как zipalign)."""
    out, central = bytearray(), bytearray()
    for name, content, compress in entries:
        raw_name = name.encode()
        crc = zlib.crc32(content) & 0xFFFFFFFF
        if compress:
            c = zlib.compressobj(9, zlib.DEFLATED, -15)
            stored, method = c.compress(content) + c.flush(), 8
        else:
            stored, method = content, 0
        offset = len(out)
        extra = b""
        if method == 0:
            pad = -(offset + 30 + len(raw_name)) % 4
            extra = b"\x00" * pad
        out += struct.pack("<IHHHHHIIIHH", 0x04034B50, 20, 0x0800, method, DOS_TIME, DOS_DATE, crc,
                           len(stored), len(content), len(raw_name), len(extra)) + raw_name + extra + stored
        central += struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, 20, 20, 0x0800, method, DOS_TIME, DOS_DATE, crc,
                               len(stored), len(content), len(raw_name), 0, 0, 0, 0, 0, offset) + raw_name
    eocd = struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, len(entries), len(entries), len(central), len(out), 0)
    return bytes(out), bytes(central), eocd


def _chunked_digest(sections):
    digests = []
    for sec in sections:
        for i in range(0, len(sec), 1 << 20):
            chunk = sec[i:i + (1 << 20)]
            digests.append(hashlib.sha256(b"\xa5" + struct.pack("<I", len(chunk)) + chunk).digest())
    return hashlib.sha256(b"\x5a" + struct.pack("<I", len(digests)) + b"".join(digests)).digest()


def lp(b):
    return struct.pack("<I", len(b)) + b


def sign_v2(contents, central, eocd, key, cert):
    """APK Signature Scheme v2, RSASSA-PKCS1-v1_5 + SHA-256 (id 0x0103)."""
    digest = _chunked_digest([contents, central, eocd])  # в EOCD смещение каталога = начало блока подписи
    algo = 0x0103
    signed_data = lp(lp(struct.pack("<I", algo) + lp(digest))) + lp(lp(cert)) + lp(b"")
    signature = rsa_sign_sha256(key, signed_data)
    signer = lp(signed_data) + lp(lp(struct.pack("<I", algo) + lp(signature))) + lp(public_key_der(key))
    value = lp(lp(signer))
    pair = struct.pack("<Q", 4 + len(value)) + struct.pack("<I", 0x7109871A) + value
    size = len(pair) + 8 + 16
    block = struct.pack("<Q", size) + pair + struct.pack("<Q", size) + b"APK Sig Block 42"
    new_eocd = bytearray(eocd)
    struct.pack_into("<I", new_eocd, 16, len(contents) + len(block))
    return contents + block + central + bytes(new_eocd)


# ───────────────────────── проверки ─────────────────────────

def secret_markers():
    marks = [b"sk-or-", b"OPENROUTER_API_KEY="]
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            name, _, value = line.partition("=")
            value = value.strip().strip('"').strip("'")
            if "KEY" in name.upper() and len(value) >= 8:
                marks.append(value.encode())
    return marks


def check_apk(apk, entries):
    names = [n for n, _, _ in entries]
    allowed = {"AndroidManifest.xml", "classes.dex", "resources.arsc", "assets/index.html", "assets/icon-192.png",
               "res/drawable-nodpi-v4/ic_fg.png", "res/mipmap-xxxhdpi-v4/ic_launcher.png",
               "res/mipmap-anydpi-v26/ic_launcher.xml"}
    extra = set(names) - allowed
    if extra:
        raise SystemExit(f"В APK лишние файлы: {sorted(extra)}")
    blobs = [apk] + [c for _, c, _ in entries]
    for mark in secret_markers():
        if any(mark in b for b in blobs):
            raise SystemExit("ОСТАНОВКА: в APK найден ключ или содержимое .env — сборка не сохранена")
    if any(".env" in n for n in names):
        raise SystemExit("ОСТАНОВКА: .env в составе APK")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--server", default="", help="адрес по умолчанию: http://IP:8000 или auto (IP этого компьютера)")
    ap.add_argument("--out", default=str(ROOT / "dist" / "QazNews-Spectrum.apk"))
    a = ap.parse_args()
    server = a.server.strip()
    if server == "auto":
        server = f"http://{detect_lan_ip()}:8000"
    elif server and not re.match(r"^https?://[^/\s]+$", server):
        ap.error("--server: укажите адрес вида http://192.168.1.10:8000")

    index, data = build_index(server)
    web = ROOT / "web"
    icon192, icon512 = (web / "icon-192.png").read_bytes(), (web / "icon-512.png").read_bytes()
    paths = {"fg": "res/drawable-nodpi-v4/ic_fg.png", "legacy": "res/mipmap-xxxhdpi-v4/ic_launcher.png",
             "adaptive": "res/mipmap-anydpi-v26/ic_launcher.xml"}
    entries = [
        ("AndroidManifest.xml", manifest_xml(), True),
        ("classes.dex", build_dex(), True),
        ("resources.arsc", resources_arsc(paths), False),
        (paths["fg"], icon512, False),
        (paths["legacy"], icon192, False),
        (paths["adaptive"], adaptive_icon_xml(), True),
        ("assets/index.html", index, True),
        ("assets/icon-192.png", icon192, False),
    ]
    key = load_or_create_key()
    cert = certificate_der(key)
    contents, central, eocd = build_zip(entries)
    apk = sign_v2(contents, central, eocd, key, cert)
    check_apk(apk, entries)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(apk)
    stories = len(data["stories"]) if data else 0
    print(f"Готово: {out} ({len(apk) / 1024 / 1024:.1f} МБ)")
    print(f"  встроенная лента: {stories} историй{', от ' + str(data['meta'].get('analyzed_at') or data['meta'].get('collected_at')) if data else ''}")
    print(f"  адрес сервера по умолчанию: {server or 'не задан (приложение найдёт ноутбук в сети само)'}")
    print("  проверено: .env и ключ OpenRouter в APK не попали")
    print(f"  SHA-256 сертификата: {hashlib.sha256(cert).hexdigest()}")


if __name__ == "__main__":
    sys.exit(main())
