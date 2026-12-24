#!/usr/bin/env python3
"""Перенос музыки из Яндекс Музыки в Deezer.

Запуск: python transfer.py  (нужен Python 3.9+, ничего устанавливать не надо).
Откроется страница в браузере. Токены никуда не сохраняются.
Оба сервиса вызываются через неофициальные интерфейсы, они могут измениться.
"""
import csv
import io
import json
import re
import secrets
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from difflib import SequenceMatcher
from http.cookiejar import Cookie, CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

YANDEX = "https://api.music.yandex.net"
DEEZER_SEARCH = "https://api.deezer.com/search"
DEEZER_GW = "https://www.deezer.com/ajax/gw-light.php"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130 Safari/537.36"


class TransferError(Exception):
    pass


def request_json(url, data=None, headers=None, opener=None, retries=4):
    """HTTP-запрос с повторами. Повторяются только чтения (без data) и ответ 429."""
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})})
    open_ = opener.open if opener else urllib.request.urlopen
    for attempt in range(retries):
        try:
            with open_(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise TransferError(f"{req.host}: доступ отклонён ({e.code}). Проверьте токен или ARL.")
            if not (e.code == 429 or (data is None and e.code >= 500)) or attempt == retries - 1:
                raise TransferError(f"{req.host}: ошибка HTTP {e.code}")
        except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as e:
            if data is not None or attempt == retries - 1:
                raise TransferError(f"{req.host}: нет связи или непонятный ответ ({e})")
        time.sleep(2 ** attempt)


# ---------- Яндекс Музыка ----------
class Yandex:
    def __init__(self, token):
        self.headers = {"Authorization": f"OAuth {token}"}
        account = self.call("/account/status").get("account") or {}
        self.uid = account.get("uid")
        if not self.uid:
            raise TransferError("Яндекс не принял токен.")

    def call(self, path, form=None):
        data = urllib.parse.urlencode(form, doseq=True).encode() if form else None
        return request_json(YANDEX + path, data, self.headers)["result"]

    def full_tracks(self, short):
        """Дополняет короткие записи {id, albumId} названиями, сохраняя порядок."""
        found = {str(s["id"]): s["track"] for s in short if s.get("track")}
        need = [f'{s["id"]}:{s["albumId"]}' if s.get("albumId") else str(s["id"])
                for s in short if str(s["id"]) not in found]
        for i in range(0, len(need), 100):
            for t in self.call("/tracks", {"track-ids": need[i:i + 100]}):
                found[str(t["id"])] = t
        result = []
        for s in short:
            t = found.get(str(s["id"]).split(":")[0]) or {}
            result.append({
                "title": t.get("title") or f'(недоступный трек {s["id"]})',
                "version": t.get("version") or "",
                "artists": [a["name"] for a in t.get("artists", []) if a.get("name")],
                "duration": (t.get("durationMs") or 0) / 1000,
            })
        return result

    def liked(self):
        return self.full_tracks(self.call(f"/users/{self.uid}/likes/tracks")["library"]["tracks"])

    def playlists(self):
        for p in self.call(f"/users/{self.uid}/playlists/list"):
            full = self.call(f'/users/{self.uid}/playlists/{p["kind"]}')
            yield p.get("title") or "Без названия", self.full_tracks(full.get("tracks") or [])


# ---------- Подбор треков ----------
VERSION_WORDS = ("remix", "live", "acoustic", "instrumental", "karaoke", "cover",
                 "remaster", "ремикс", "акустика", "минус")


def norm(text):
    text = unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")
    text = re.sub(r"[\(\[].*?[\)\]]", " ", text)          # (feat. ...), [Remastered]
    text = re.sub(r"\b(feat|ft)\b\.?.*", " ", text)
    return " ".join(re.sub(r"[^\w]+", " ", text).split())


def similar(a, b):
    return SequenceMatcher(None, norm(a), norm(b)).ratio()


def versions(text):
    return {w for w in VERSION_WORDS if re.search(rf"\b{w}", text.casefold())}


def pick(track, candidates):
    """Возвращает (кандидат, точное_ли_совпадение) или (None, False)."""
    best, best_score, best_exact = None, 0, False
    wanted = versions(f'{track["title"]} {track["version"]}')
    for c in candidates:
        if c.get("readable") is False:
            continue
        title = similar(track["title"], c.get("title_short") or c.get("title", ""))
        artist = max((similar(a, c["artist"]["name"]) for a in track["artists"]), default=0)
        diff = abs(track["duration"] - c.get("duration", 0)) if track["duration"] else 99
        same_version = wanted == versions(c.get("title", ""))
        # Исполнитель может быть записан латиницей: тогда верим названию и длительности.
        if title < 0.8 or (artist < 0.6 and not (title > 0.95 and diff <= 2)):
            continue
        score = title * 2 + artist * 2 + (1 if diff <= 3 else 0) + (1 if same_version else 0)
        if score > best_score:
            best, best_score = c, score
            best_exact = artist >= 0.8 and title >= 0.9 and diff <= 7 and same_version
    return best, best_exact


class Deezer:
    def __init__(self, arl):
        jar = CookieJar()
        jar.set_cookie(Cookie(0, "arl", arl, None, False, ".deezer.com", True, True, "/", True,
                              True, None, False, None, None, {}))
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        self.token = "null"
        user = self.gw("deezer.getUserData")
        if not user.get("USER", {}).get("USER_ID"):
            raise TransferError("Deezer не принял ARL. Скопируйте cookie заново.")
        self.token = user["checkForm"]

    def gw(self, method, body=None):
        query = urllib.parse.urlencode(
            {"method": method, "api_version": "1.0", "input": "3", "api_token": self.token})
        reply = request_json(f"{DEEZER_GW}?{query}", json.dumps(body or {}).encode(),
                             {"Content-Type": "application/json"}, self.opener)
        if reply.get("error"):
            raise TransferError(f'Deezer {method}: {reply["error"]}')
        return reply["results"]

    def search(self, query):
        url = f"{DEEZER_SEARCH}?{urllib.parse.urlencode({'q': query, 'limit': 15})}"
        for attempt in range(5):
            time.sleep(0.12)                              # лимит: 50 запросов за 5 секунд
            reply = request_json(url)
            error = reply.get("error")
            if not error:
                return reply.get("data", [])
            if error.get("code") != 4:                    # 4 = превышена квота
                raise TransferError(f"Поиск Deezer: {error}")
            time.sleep(2 + attempt)
        raise TransferError("Поиск Deezer: слишком много запросов, попробуйте позже.")

    def find(self, track):
        artist = track["artists"][0] if track["artists"] else ""
        title = track["title"].replace('"', " ")
        queries = [f'artist:"{artist.replace(chr(34), " ")}" track:"{title}"',
                   f"{artist} {title}", title]
        fallback = None
        for q in queries:
            match, exact = pick(track, self.search(q))
            if match and exact:
                return match, True
            fallback = fallback or match
        return fallback, False

    def create_playlist(self, title, ids):
        first, rest = ids[:50], ids[50:]
        playlist = self.gw("playlist.create", {
            "title": title, "description": "Из Яндекс Музыки", "status": 0,
            "songs": [[i, 0] for i in first]})
        for i in range(0, len(rest), 50):
            self.gw("playlist.addSongs", {
                "playlist_id": playlist, "offset": -1,
                "songs": [[x, 0] for x in rest[i:i + 50]]})

    def like(self, track_id):
        try:
            self.gw("favorite_song.add", {"SNG_ID": track_id})
        except TransferError as e:
            if "EXIST" not in str(e):                     # уже в избранном — не ошибка
                raise


# ---------- Перенос ----------
state = {"running": False, "log": [], "report": []}


def log(message):
    state["log"].append(message)


def match_all(deezer, name, tracks):
    ids = []
    for n, track in enumerate(tracks, 1):
        label = f'{", ".join(track["artists"])} — {track["title"]} {track["version"]}'.strip()
        match, exact = deezer.find(track)
        if not match:
            state["report"].append([name, label, "не найден", ""])
        else:
            if match["id"] not in ids:
                ids.append(match["id"])
            if not exact:
                state["report"].append(
                    [name, label, "проверьте", f'{match["artist"]["name"]} — {match["title"]}'])
        if n % 20 == 0 or n == len(tracks):
            log(f"{name}: обработано {n} из {len(tracks)}")
    log(f"{name}: найдено {len(ids)} из {len(tracks)}")
    return ids


def run(token, arl, liked, playlists, dry_run):
    try:
        yandex, deezer = Yandex(token), Deezer(arl)
        log("Оба аккаунта подключены." + (" Пробный режим: в Deezer ничего не меняется." if dry_run else ""))
        if liked:
            ids = match_all(deezer, "Мне нравится", yandex.liked())
            if not dry_run:
                # Яндекс отдаёт новые треки первыми, поэтому добавляем с конца.
                for n, track_id in enumerate(reversed(ids), 1):
                    deezer.like(track_id)
                    time.sleep(0.2)
                    if n % 50 == 0 or n == len(ids):
                        log(f"Добавлено в избранное: {n} из {len(ids)}")
        if playlists:
            for title, tracks in yandex.playlists():
                ids = match_all(deezer, title, tracks)
                if ids and not dry_run:
                    deezer.create_playlist(title, ids)
                    log(f"Создан плейлист «{title}»")
        log("Готово.")
    except TransferError as e:
        log(f"Остановлено: {e}")
    except Exception as e:  # неожиданный формат ответа и т. п.
        log(f"Остановлено из-за непредвиденной ошибки: {type(e).__name__}: {e}")
    finally:
        state["running"] = False


def report_csv():
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(["Плейлист", "Трек в Яндексе", "Статус", "Что подобрано в Deezer"])
    for row in state["report"]:
        # защита от формул при открытии в Excel
        writer.writerow(["'" + c if c[:1] in "=+-@" else c for c in row])
    return out.getvalue().encode("utf-8-sig")


# ---------- Интерфейс ----------
KEY = secrets.token_urlsafe(24)
PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Перенос музыки</title>
<style>
body{font:16px system-ui,sans-serif;max-width:640px;margin:32px auto;padding:0 16px}
input[type=password]{width:100%;box-sizing:border-box;padding:8px;margin:4px 0 14px}
button{padding:10px 22px;font-size:16px}
pre{background:#f3f3f3;color:#111;padding:12px;white-space:pre-wrap;max-height:320px;overflow:auto}
label{display:block}
</style>
<h1>Яндекс Музыка → Deezer</h1>
<form id="f">
<label>Токен Яндекс Музыки<input type="password" id="token" required></label>
<label>Cookie ARL из Deezer<input type="password" id="arl" required></label>
<label><input type="checkbox" id="liked" checked> Треки «Мне нравится»</label>
<label><input type="checkbox" id="playlists" checked> Мои плейлисты</label>
<label><input type="checkbox" id="dry" checked> Пробный режим (только поиск, без изменений)</label>
<p><button id="go">Запустить</button></p></form>
<pre id="log"></pre>
<p><a id="report" href="/report.csv?key=__KEY__" hidden>Скачать отчёт (CSV)</a></p>
<script>
const $ = id => document.getElementById(id), headers = {"X-Key": "__KEY__"};
$("f").onsubmit = async e => {
  e.preventDefault();
  const r = await fetch("/start", {method: "POST", headers, body: JSON.stringify({
    token: $("token").value.trim(), arl: $("arl").value.trim(),
    liked: $("liked").checked, playlists: $("playlists").checked, dry: $("dry").checked})});
  if (!r.ok) $("log").textContent = await r.text();
};
setInterval(async () => {
  try {
    const s = await (await fetch("/status", {headers})).json();
    if (s.log.length) $("log").textContent = s.log.join("\\n");
    $("go").disabled = s.running;
    $("report").hidden = s.running || !s.log.length;
  } catch { $("log").textContent = "Приложение закрыто. Запустите его снова."; }
}, 1000);
</script></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, code, body, kind="text/plain; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def local(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if not self.local():
            return self.send(403, b"forbidden")
        if url.path == "/":
            return self.send(200, PAGE.replace("__KEY__", KEY).encode(), "text/html; charset=utf-8")
        if url.path == "/status" and self.headers.get("X-Key") == KEY:
            body = json.dumps({"running": state["running"], "log": state["log"]}).encode()
            return self.send(200, body, "application/json")
        if url.path == "/report.csv" and urllib.parse.parse_qs(url.query).get("key") == [KEY]:
            return self.send(200, report_csv(), "text/csv; charset=utf-8",
                             {"Content-Disposition": "attachment; filename=report.csv"})
        self.send(404, b"not found")

    def do_POST(self):
        if not self.local() or self.path != "/start" or self.headers.get("X-Key") != KEY:
            return self.send(403, b"forbidden")
        if state["running"]:
            return self.send(409, "Перенос уже идёт.".encode())
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        state.update(running=True, log=["Подключаюсь…"], report=[])
        threading.Thread(target=run, daemon=True, args=(
            body["token"], body["arl"], body["liked"], body["playlists"], body["dry"])).start()
        self.send(200, b"ok")


def main():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"Приложение открыто: {url}\nЧтобы закрыть, нажмите Ctrl+C.")
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
