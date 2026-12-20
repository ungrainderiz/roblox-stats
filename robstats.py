#!/usr/bin/env python3
"""robstats : suivi et analyse des stats de jeux Roblox.

Aucune dependance : Python 3.9+ standard seulement.

Commandes :
  python robstats.py serve [--port 8765] [--every 10]
        Tableau de bord sur http://127.0.0.1:8765 et releve automatique
        des donnees publiques toutes les N minutes tant qu'il tourne.
        Avec une cle ROBLOX_API_KEY dans stats/.env (permission
        universe-datastores.objects:read), lit aussi chaque minute les
        compteurs du jeu (DataStore « Telemetry ») : presque en direct.
  python robstats.py collect            Un releve public maintenant.
  python robstats.py add <id> [--mine]  Suivre un jeu (universeId ou placeId).
  python robstats.py remove <universeId>
  python robstats.py list               Jeux suivis.
  python robstats.py search "<texte>"   Chercher des jeux similaires.
  python robstats.py analytics [--days 90]
        Lit tes analytics privees via Open Cloud (cle ROBLOX_API_KEY
        dans stats/.env, permission universe.analytics:read).
  python robstats.py import <fichier.json>
        Importe des reponses Open Cloud deja telechargees (format : voir
        LISEZMOI.md). C'est ce que fait Claude via le MCP Studio.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "data" / "stats.db"
CONFIG_PATH = ROOT / "config.json"
ENV_PATH = ROOT / ".env"
DASHBOARD = ROOT / "dashboard.html"
DETAIL_PATH = ROOT / "analytics.json"  # chiffres du Creator Dashboard, publies
UA = "robstats/1.0 (outil local de suivi)"

# Metriques Open Cloud lues pour tes propres jeux.
ANALYTICS_METRICS = [
    "DailyActiveUsers",
    "Visits",
    "AverageSessionLengthMinutes",
    "AveragePlayTimeMinutesPerDAU",
    "ForwardD1Retention",
    "ForwardD7Retention",
    "DailyRevenue",
    "AverageRevenuePerUser",
    "PayingUsers",
    "ImpressionCVR",
]
BENCHMARK_METRICS = [
    "ForwardD1Retention",
    "ForwardD7Retention",
    "AverageSessionLengthMinutes",
]

_db_lock = threading.Lock()


# --------------------------------------------------------------------- outils
def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


def http_json(url: str, method: str = "GET", body=None, headers=None, tries: int = 4):
    """Appel HTTP JSON avec nouvel essai (delai croissant) sur 429 et 5xx."""
    data = json.dumps(body).encode() if body is not None else None
    h = {"User-Agent": UA, "Accept": "application/json"}
    if data is not None:
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    delay = 2.0
    for attempt in range(tries):
        req = urllib.request.Request(url, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read().decode() or "null")
        except urllib.error.HTTPError as e:
            payload = e.read().decode(errors="replace")
            if e.code in (429, 500, 502, 503, 504) and attempt < tries - 1:
                wait = float(e.headers.get("Retry-After") or delay)
                log(f"HTTP {e.code} sur {url.split('?')[0]}, nouvel essai dans {wait:.0f} s")
                time.sleep(wait)
                delay *= 2
                continue
            try:
                return e.code, json.loads(payload)
            except ValueError:
                return e.code, {"error": payload[:300]}
        except urllib.error.URLError as e:
            if attempt < tries - 1:
                time.sleep(delay)
                delay *= 2
                continue
            raise RuntimeError(f"reseau indisponible : {e.reason}") from e
    raise RuntimeError("echec apres plusieurs essais")


def load_env() -> dict:
    env = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    # strip : un secret GitHub collé avec un retour à la ligne final est refusé dans l'en-tête HTTP
    env.update({k: v.strip() for k, v in os.environ.items() if k.startswith("ROBLOX_")})
    return env


def iso_day(d: dt.date) -> str:
    return f"{d.isoformat()}T00:00:00Z"


# ------------------------------------------------------------------- config
def load_config() -> dict:
    if CONFIG_PATH.exists():
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    return {"collect_every_minutes": 10, "games": []}


def load_detail() -> dict:
    """Statistiques detaillees recopiees du Creator Dashboard, par universeId."""
    if DETAIL_PATH.exists():
        return json.loads(DETAIL_PATH.read_text(encoding="utf-8"))
    return {}


def save_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def resolve_universe(any_id: int) -> int:
    """Accepte un universeId ou un placeId et renvoie l'universeId."""
    st, js = http_json(f"https://apis.roblox.com/universes/v1/places/{any_id}/universe")
    if st == 200 and js and js.get("universeId"):
        return int(js["universeId"])
    return int(any_id)


def add_game(any_id: int, mine: bool = False, label: str | None = None) -> dict:
    cfg = load_config()
    uid = resolve_universe(any_id)
    for g in cfg["games"]:
        if g["universeId"] == uid:
            if g.pop("hidden", None):  # jeu masque : on le reaffiche
                save_config(cfg)
            return g
    st, js = http_json(f"https://games.roblox.com/v1/games?universeIds={uid}")
    name = None
    if st == 200 and js.get("data") and js["data"][0].get("id"):
        name = js["data"][0]["name"]
    g = {"universeId": uid, "label": label or name or f"Jeu {uid}", "mine": mine}
    cfg["games"].append(g)
    save_config(cfg)
    return g


def remove_game(uid: int) -> bool:
    cfg = load_config()
    before = len(cfg["games"])
    cfg["games"] = [g for g in cfg["games"] if g["universeId"] != uid]
    save_config(cfg)
    return len(cfg["games"]) < before


# ----------------------------------------------------------------------- base
def db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS games(
            universe_id INTEGER PRIMARY KEY, place_id INTEGER, name TEXT,
            creator TEXT, created TEXT, updated TEXT, icon_url TEXT,
            available INTEGER, checked_at INTEGER);
        CREATE TABLE IF NOT EXISTS snapshots(
            ts INTEGER, universe_id INTEGER, playing INTEGER, visits INTEGER,
            favorites INTEGER, up INTEGER, down INTEGER,
            PRIMARY KEY(ts, universe_id));
        CREATE TABLE IF NOT EXISTS analytics(
            universe_id INTEGER, metric TEXT, time TEXT, value REAL,
            fetched_at INTEGER, PRIMARY KEY(universe_id, metric, time));
        CREATE TABLE IF NOT EXISTS benchmarks(
            universe_id INTEGER, metric TEXT, percentile TEXT, time TEXT,
            value REAL, btype TEXT, genre TEXT,
            PRIMARY KEY(universe_id, metric, percentile, time));
        CREATE TABLE IF NOT EXISTS telemetry(
            universe_id INTEGER, day TEXT, payload TEXT,
            PRIMARY KEY(universe_id, day));
        """
    )
    return con


# --------------------------------------------------------- releve public
def collect() -> dict:
    """Un releve des donnees publiques pour tous les jeux suivis (3 appels)."""
    cfg = load_config()
    ids = [g["universeId"] for g in cfg["games"]]
    if not ids:
        return {"ok": False, "message": "aucun jeu suivi"}
    joined = ",".join(map(str, ids))
    st, games = http_json(f"https://games.roblox.com/v1/games?universeIds={joined}")
    if st != 200:
        raise RuntimeError(f"games API : HTTP {st} {games}")
    st2, votes = http_json(f"https://games.roblox.com/v1/games/votes?universeIds={joined}")
    st3, icons = http_json(
        f"https://thumbnails.roblox.com/v1/games/icons?universeIds={joined}"
        "&size=150x150&format=Png&isCircular=false"
    )
    vmap = {v["id"]: v for v in (votes or {}).get("data", [])} if st2 == 200 else {}
    imap = {i["targetId"]: i.get("imageUrl") for i in (icons or {}).get("data", [])} if st3 == 200 else {}
    now = int(time.time())
    stored, unavailable = 0, []
    with _db_lock, db() as con:
        # Un jeu prive revient avec id = 0 : on l'identifie par son absence.
        gmap = {g["id"]: g for g in games.get("data", []) if g.get("id")}
        for uid in ids:
            g = gmap.get(uid, {})
            ok = bool(g)
            con.execute(
                """INSERT INTO games(universe_id, place_id, name, creator, created, updated,
                       icon_url, available, checked_at) VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(universe_id) DO UPDATE SET
                       place_id=COALESCE(excluded.place_id, place_id),
                       name=COALESCE(excluded.name, name),
                       creator=COALESCE(excluded.creator, creator),
                       created=COALESCE(excluded.created, created),
                       updated=COALESCE(excluded.updated, updated),
                       icon_url=COALESCE(excluded.icon_url, icon_url),
                       available=excluded.available, checked_at=excluded.checked_at""",
                (
                    uid,
                    g.get("rootPlaceId") if ok else None,
                    g.get("name") if ok else None,
                    (g.get("creator") or {}).get("name") if ok else None,
                    g.get("created") if ok else None,
                    g.get("updated") if ok else None,
                    imap.get(uid),
                    1 if ok else 0,
                    now,
                ),
            )
            if not ok:
                unavailable.append(uid)
                continue  # pas de zeros inventes pour un jeu prive
            v = vmap.get(uid, {})
            con.execute(
                "INSERT OR REPLACE INTO snapshots VALUES(?,?,?,?,?,?,?)",
                (now, uid, g.get("playing"), g.get("visits"), g.get("favoritedCount"),
                 v.get("upVotes"), v.get("downVotes")),
            )
            stored += 1
    msg = f"releve : {stored} jeu(x) enregistre(s)"
    if unavailable:
        msg += f", {len(unavailable)} non public(s) : {', '.join(map(str, unavailable))}"
    return {"ok": True, "message": msg, "ts": now}


def search(query: str, limit: int = 15) -> list[dict]:
    q = urllib.parse.quote(query)
    st, js = http_json(
        f"https://apis.roblox.com/search-api/omni-search?searchQuery={q}&sessionId=robstats&pageType=all"
    )
    out = []
    for grp in (js or {}).get("searchResults", []):
        for c in grp.get("contents", []):
            if c.get("contentType") == "Game":
                out.append({
                    "universeId": c["universeId"], "name": c["name"],
                    "playing": c.get("playerCount"), "up": c.get("totalUpVotes"),
                    "down": c.get("totalDownVotes"), "creator": c.get("creatorName"),
                })
    return out[:limit]


# ------------------------------------------------------- analytics privees
def parse_metric_response(js) -> list[tuple[str, float]]:
    if isinstance(js, list):  # forme courte : [[date, valeur], ...]
        return [(t[:10], float(v)) for t, v in js if v is not None]
    pts = []
    for series in (js.get("response") or {}).get("values", []):
        if series.get("breakdowns"):
            continue
        for p in series.get("dataPoints", []):
            if p.get("value") is not None:
                pts.append((p["time"][:10], float(p["value"])))
    return pts


def parse_benchmark_response(js: dict) -> list[tuple[str, str, float, str, str]]:
    if "result" not in js:  # forme courte : {"type":..., "genre":..., "50": [[date, v]], "90": [...]}
        return [(pct, t[:10], float(v), js.get("type", ""), js.get("genre", ""))
                for pct, pts in js.items() if pct.isdigit() for t, v in pts]
    out = []
    for series in (js.get("result") or {}).get("values", []):
        pct = next((b["value"] for b in series.get("breakdownValue", [])
                    if b.get("dimension") == "Percentile"), "?")
        for p in series.get("dataPoints", []):
            md = p.get("metadata") or {}
            out.append((pct, p["time"][:10], float(p["value"]),
                        md.get("benchmarkType", ""), md.get("genre", "")))
    return out


def store_analytics(uid: int, metrics: dict, benchmarks: dict) -> dict:
    now = int(time.time())
    counts = {}
    with _db_lock, db() as con:
        for metric, js in metrics.items():
            pts = parse_metric_response(js or {})
            con.executemany(
                "INSERT OR REPLACE INTO analytics VALUES(?,?,?,?,?)",
                [(uid, metric, t, v, now) for t, v in pts],
            )
            counts[metric] = len(pts)
        for metric, js in benchmarks.items():
            rows = parse_benchmark_response(js or {})
            con.executemany(
                "INSERT OR REPLACE INTO benchmarks VALUES(?,?,?,?,?,?,?)",
                [(uid, metric, pct, t, v, bt, ge) for pct, t, v, bt, ge in rows],
            )
            counts[f"benchmark:{metric}"] = len(rows)
    return counts


def fetch_analytics(days: int = 90) -> None:
    key = load_env().get("ROBLOX_API_KEY")
    if not key:
        sys.exit("Pas de cle : ajoute ROBLOX_API_KEY=... dans stats/.env (voir LISEZMOI.md).")
    hdr = {"x-api-key": key}
    end = dt.date.today()
    start = end - dt.timedelta(days=days)
    for g in load_config()["games"]:
        if not g.get("mine"):
            continue
        uid = g["universeId"]
        metrics, benches = {}, {}
        for m in ANALYTICS_METRICS:
            body = {"metric": m, "granularity": "OneDay",
                    "startTime": iso_day(start), "endTime": iso_day(end + dt.timedelta(days=1))}
            st, js = http_json(
                f"https://apis.roblox.com/analytics-query-api/v1/universes/{uid}/metrics",
                "POST", body, hdr)
            polls = 0
            while st in (200, 202) and js and not js.get("done") and polls < 30:
                time.sleep(2)
                polls += 1
                st, js = http_json(f"https://apis.roblox.com/analytics-query-api/{js['path']}", headers=hdr)
            if st == 200 and js.get("done") and "response" in js:
                metrics[m] = js
            else:
                log(f"{m} : HTTP {st} {str(js)[:160]}")
        for m in BENCHMARK_METRICS:
            body = {"metric": m, "startTime": iso_day(start), "endTime": iso_day(end)}
            st, js = http_json(
                f"https://apis.roblox.com/analytics-benchmark/v1/universes/{uid}/benchmarks",
                "POST", body, hdr)
            if st == 200:
                benches[m] = js
            else:
                log(f"benchmark {m} : HTTP {st} {str(js)[:160]}")
        log(f"{g['label']} : {store_analytics(uid, metrics, benches)}")


def store_telemetry(uid: int, days: dict) -> int:
    """Jours du DataStore « Telemetry » du jeu : {"AAAA-MM-JJ": {etapes, departs, erreurs, sessions, minutes}}.
    Une cle jour_AAAA-MM-JJ ou studio_AAAA-MM-JJ est acceptee telle quelle."""
    rows = []
    for day, payload in days.items():
        day = day.replace("jour_", "")
        if day.startswith("studio_"):
            continue  # playtests Studio : pas des vrais joueurs
        rows.append((uid, day[:10], json.dumps(payload, ensure_ascii=False)))
    with _db_lock, db() as con:
        con.executemany("INSERT OR REPLACE INTO telemetry VALUES(?,?,?)", rows)
    return len(rows)


# ------------------------------------------- compteurs du jeu, presque en direct
LIVE_EVERY = 60          # secondes : le jeu ecrit lui-meme ses compteurs chaque minute
LIVE_HISTORY_DAYS = 30   # jours relus a la premiere lecture reussie
LIVE = {"ok": None, "at": None, "message": "pas encore lu"}


def read_telemetry_day(uid: int, day: str, key: str) -> dict | None:
    """Un jour du DataStore « Telemetry » ; None si personne n'a joue ce jour-la."""
    q = urllib.parse.urlencode({"datastoreName": "Telemetry", "entryKey": f"jour_{day}"})
    st, js = http_json(
        f"https://apis.roblox.com/datastores/v1/universes/{uid}/standard-datastores/datastore/entries/entry?{q}",
        headers={"x-api-key": key}, tries=2)
    if st == 200 and isinstance(js, dict):
        return js
    if st in (204, 404):
        return None
    if st in (401, 403):
        raise RuntimeError(f"cle refusee (HTTP {st}) : il faut universe-datastores.objects:read sur le DataStore Telemetry de ce jeu")
    raise RuntimeError(f"DataStore : HTTP {st}")


def live_once(key: str, history: bool) -> None:
    now = dt.datetime.now(dt.timezone.utc)
    back = LIVE_HISTORY_DAYS if history else 1 if now.hour == 0 else 0  # apres minuit : finit aussi la veille
    for g in load_config()["games"]:
        if not g.get("mine") or g.get("hidden"):
            continue
        found = {}
        for i in range(back + 1):
            day = (now.date() - dt.timedelta(days=i)).isoformat()
            js = read_telemetry_day(g["universeId"], day, key)
            if js is not None:
                found[day] = js
        if found:
            store_telemetry(g["universeId"], found)


def live_loop(stop: threading.Event) -> None:
    done_history = False
    while not stop.is_set():
        key = load_env().get("ROBLOX_API_KEY")  # relu a chaque tour : pas besoin de relancer
        if not key:
            LIVE.update(ok=None, message="pas de cle ROBLOX_API_KEY dans stats/.env")
        else:
            try:
                live_once(key, not done_history)
                done_history = True
                LIVE.update(ok=True, at=int(time.time()), message="")
            except Exception as e:  # noqa: BLE001
                LIVE.update(ok=False, message=str(e))
                log(f"lecture en direct echouee : {e}")
        stop.wait(LIVE_EVERY)


def import_file(path: str) -> None:
    js = json.loads(Path(path).read_text(encoding="utf-8-sig"))  # -sig : accepte un BOM (fichiers Windows)
    uid = int(js["universeId"])
    log(f"import {uid} : {store_analytics(uid, js.get('metrics', {}), js.get('benchmarks', {}))}")
    if js.get("telemetry"):
        log(f"import {uid} : {store_telemetry(uid, js['telemetry'])} jour(s) de telemetrie")


# ------------------------------------------------------------------- donnees
def dashboard_data() -> dict:
    cfg = load_config()
    with _db_lock, db() as con:
        con.row_factory = sqlite3.Row
        games = {r["universe_id"]: dict(r) for r in con.execute("SELECT * FROM games")}
        snaps = {}
        for r in con.execute("SELECT * FROM snapshots ORDER BY ts"):
            snaps.setdefault(r["universe_id"], []).append(
                [r["ts"], r["playing"], r["visits"], r["favorites"], r["up"], r["down"]])
        ana = {}
        for r in con.execute("SELECT * FROM analytics ORDER BY time"):
            ana.setdefault(r["universe_id"], {}).setdefault(r["metric"], []).append([r["time"], r["value"]])
        bench = {}
        for r in con.execute("SELECT * FROM benchmarks ORDER BY time"):
            bench.setdefault(r["universe_id"], {}).setdefault(r["metric"], {}).setdefault(
                r["percentile"], []).append([r["time"], r["value"], r["btype"], r["genre"]])
        tele = {}
        for r in con.execute("SELECT * FROM telemetry ORDER BY day"):
            tele.setdefault(r["universe_id"], {})[r["day"]] = json.loads(r["payload"])
        last = con.execute("SELECT MAX(ts) FROM snapshots").fetchone()[0]
        last_ana = con.execute("SELECT MAX(fetched_at) FROM analytics").fetchone()[0]
    tracked, detail = [], load_detail()
    for g in cfg["games"]:
        if g.get("hidden"):
            continue  # toujours releve, mais pas affiche
        uid = g["universeId"]
        meta = games.get(uid, {})
        tracked.append({
            "universeId": uid, "label": g["label"], "mine": bool(g.get("mine")),
            "name": meta.get("name"), "creator": meta.get("creator"),
            "placeId": meta.get("place_id"), "icon": meta.get("icon_url"),
            "available": meta.get("available"), "created": meta.get("created"),
            "snapshots": snaps.get(uid, []),
            "analytics": ana.get(uid, {}), "benchmarks": bench.get(uid, {}),
            "telemetry": tele.get(uid, {}), "detail": detail.get(str(uid)),
        })
    return {"games": tracked, "lastCollect": last, "lastAnalytics": last_ana,
            "collectEvery": cfg.get("collect_every_minutes", 10), "now": int(time.time()),
            "live": dict(LIVE)}


# --------------------------------------------------------------------- serveur
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # silencieux
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        try:
            if u.path in ("/", "/index.html"):
                self._send(200, DASHBOARD.read_bytes(), "text/html; charset=utf-8")
            elif u.path == "/api/data":
                self._json(dashboard_data())
            elif u.path == "/api/search":
                self._json(search(q.get("q", [""])[0]))
            else:
                self._send(404, b"introuvable", "text/plain")
        except Exception as e:  # noqa: BLE001
            self._json({"ok": False, "message": str(e)}, 500)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        try:
            if u.path == "/api/collect":
                self._json(collect())
            elif u.path == "/api/add":
                g = add_game(int(q["id"][0]))
                collect()
                self._json({"ok": True, "game": g})
            elif u.path == "/api/remove":
                self._json({"ok": remove_game(int(q["id"][0]))})
            else:
                self._send(404, b"introuvable", "text/plain")
        except Exception as e:  # noqa: BLE001
            self._json({"ok": False, "message": str(e)}, 500)


def collector_loop(every_min: float, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            log(collect()["message"])
        except Exception as e:  # noqa: BLE001
            log(f"releve echoue : {e}")
        stop.wait(every_min * 60)


def serve(port: int, every: float | None) -> None:
    every = every or load_config().get("collect_every_minutes", 10)
    stop = threading.Event()
    if every > 0:
        threading.Thread(target=collector_loop, args=(every, stop), daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=live_loop, args=(stop,), daemon=True).start()
    log(f"Tableau de bord : http://127.0.0.1:{port}  (releve toutes les {every:g} min, Ctrl+C pour arreter)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        srv.server_close()


# ------------------------------------------------------------------------ main
def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description="Suivi des stats de jeux Roblox")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve"); s.add_argument("--port", type=int, default=8765); s.add_argument("--every", type=float)
    sub.add_parser("collect")
    a = sub.add_parser("add"); a.add_argument("id", type=int); a.add_argument("--mine", action="store_true"); a.add_argument("--label")
    r = sub.add_parser("remove"); r.add_argument("id", type=int)
    sub.add_parser("list")
    se = sub.add_parser("search"); se.add_argument("query")
    an = sub.add_parser("analytics"); an.add_argument("--days", type=int, default=90)
    im = sub.add_parser("import"); im.add_argument("file")
    args = p.parse_args()

    if args.cmd == "serve":
        serve(args.port, args.every)
    elif args.cmd == "collect":
        log(collect()["message"])
    elif args.cmd == "add":
        g = add_game(args.id, args.mine, args.label)
        log(f"suivi : {g['label']} (universe {g['universeId']})")
    elif args.cmd == "remove":
        log("retire" if remove_game(args.id) else "introuvable")
    elif args.cmd == "list":
        for g in load_config()["games"]:
            print(f"{g['universeId']:>14}  {'[moi] ' if g.get('mine') else ''}{g['label']}")
    elif args.cmd == "search":
        for r_ in search(args.query):
            tot = (r_["up"] or 0) + (r_["down"] or 0)
            like = f"{100 * (r_['up'] or 0) / tot:.0f} %" if tot else "-"
            print(f"{r_['universeId']:>14}  {r_['playing'] or 0:>7} en ligne  {like:>5}  {r_['name']}")
    elif args.cmd == "analytics":
        fetch_analytics(args.days)
    elif args.cmd == "import":
        import_file(args.file)


if __name__ == "__main__":
    main()
