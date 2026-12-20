#!/usr/bin/env python3
"""Version GitHub de robstats : releve par GitHub Actions, site par GitHub Pages.

  python gh.py collect          Releve public -> data/snapshots.csv, puis build.
  python gh.py build            Regenere docs/index.html et docs/data.json.
  python gh.py export <dossier> (en local) Prepare un dossier pret a envoyer sur
                                GitHub, avec l'historique deja releve sur ce PC.

Vont sur GitHub : les chiffres publics et les totaux choisis dans analytics.json.
Le reste des analytics privees reste sur ton PC, dans la version locale.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path

import robstats as rs

ROOT = Path(__file__).resolve().parent
CSV_PATH = ROOT / "data" / "snapshots.csv"
GAMES_PATH = ROOT / "data" / "games.json"
DOCS = ROOT / "docs"
FIELDS = ["ts", "universe_id", "playing", "visits", "favorites", "up", "down"]
FULL_RES_DAYS = 14  # au-dela, un point par heure dans data.json
TELE_PATH = ROOT / "data" / "telemetry.json"   # parcours des joueurs (DataStore Telemetry), sans les erreurs
TELE_HISTORY_DAYS = 30

WORKFLOW = """name: Releve des stats
on:
  schedule:
    - cron: "7,22,37,52 * * * *"   # toutes les 15 min (GitHub peut retarder)
  workflow_dispatch:
permissions:
  contents: write
concurrency:
  group: releve
  cancel-in-progress: false
jobs:
  releve:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@v4
      - name: Releve Roblox
        run: python3 gh.py collect
        env:
          ROBLOX_API_KEY: ${{ secrets.ROBLOX_API_KEY }}
      - name: Enregistrer
        run: |
          git config user.name "github-actions[bot]"
          git config user.email "41898699+github-actions[bot]@users.noreply.github.com"
          git add data docs
          git diff --cached --quiet && exit 0
          git commit -m "Releve $(date -u +%Y-%m-%dT%H:%MZ)"
          git pull --rebase --quiet
          git push
"""

README = """# Stats Elemix

Tableau de bord public : voir l'onglet **Settings → Pages** pour l'adresse.

- Un releve des chiffres publics (joueurs en ligne, visites, favoris, votes) est fait
  toutes les 15 minutes par GitHub Actions (`.github/workflows/collect.yml`).
- L'historique est dans `data/snapshots.csv`, le site dans `docs/`.
- Jeux suivis : `config.json` (modifiable directement sur GitHub). `"hidden": true` = releve mais pas affiche.
- Lancer un releve a la main : onglet **Actions → Releve des stats → Run workflow**.
"""


def load_games() -> dict:
    if GAMES_PATH.exists():
        return {int(k): v for k, v in json.loads(GAMES_PATH.read_text(encoding="utf-8")).items()}
    return {}


def collect() -> None:
    cfg = rs.load_config()
    ids = [g["universeId"] for g in cfg["games"]]
    joined = ",".join(map(str, ids))
    st, games = rs.http_json(f"https://games.roblox.com/v1/games?universeIds={joined}")
    if st != 200:
        sys.exit(f"games API : HTTP {st} {games}")
    st2, votes = rs.http_json(f"https://games.roblox.com/v1/games/votes?universeIds={joined}")
    st3, icons = rs.http_json(
        f"https://thumbnails.roblox.com/v1/games/icons?universeIds={joined}&size=150x150&format=Png&isCircular=false")
    vmap = {v["id"]: v for v in (votes or {}).get("data", [])} if st2 == 200 else {}
    imap = {i["targetId"]: i.get("imageUrl") for i in (icons or {}).get("data", [])} if st3 == 200 else {}
    gmap = {g["id"]: g for g in games.get("data", []) if g.get("id")}
    now = int(time.time())
    meta = load_games()
    CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    new = not CSV_PATH.exists()
    n = 0
    with CSV_PATH.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(FIELDS)
        for uid in ids:
            g = gmap.get(uid)
            m = meta.setdefault(uid, {})
            m["available"] = 1 if g else 0
            if imap.get(uid):
                m["icon_url"] = imap[uid]
            if not g:
                continue
            m.update(place_id=g.get("rootPlaceId"), name=g.get("name"),
                     creator=(g.get("creator") or {}).get("name"), created=g.get("created"))
            v = vmap.get(uid, {})
            w.writerow([now, uid, g.get("playing"), g.get("visits"), g.get("favoritedCount"),
                        v.get("upVotes"), v.get("downVotes")])
            n += 1
    GAMES_PATH.write_text(json.dumps({str(k): v for k, v in meta.items()}, ensure_ascii=False, indent=1),
                          encoding="utf-8")
    print(f"releve : {n} jeu(x)")
    collect_telemetry()
    build()


def collect_telemetry() -> None:
    """Compteurs du DataStore « Telemetry » des jeux "mine" -> data/telemetry.json, SANS les erreurs.
    Il faut le secret ROBLOX_API_KEY du depot (permission universe-datastores.objects:read) ; sinon rien."""
    key = rs.load_env().get("ROBLOX_API_KEY")
    if not key:
        print("telemetrie : pas de secret ROBLOX_API_KEY, ignoree")
        return
    tele = json.loads(TELE_PATH.read_text(encoding="utf-8")) if TELE_PATH.exists() else {}
    today = dt.datetime.now(dt.timezone.utc).date()
    for g in rs.load_config()["games"]:
        if not g.get("mine") or g.get("hidden"):
            continue
        uid = str(g["universeId"])
        days = tele.setdefault(uid, {})
        back = 1 if days else TELE_HISTORY_DAYS  # premiere fois : tout l'historique, ensuite aujourd'hui + hier
        try:
            for i in range(back + 1):
                day = (today - dt.timedelta(days=i)).isoformat()
                js = rs.read_telemetry_day(g["universeId"], day, key)
                if js is not None:
                    days[day] = {k: v for k, v in js.items() if k not in ("erreurs", "erreursIgnorees")}
        except Exception as e:  # cle refusee, Roblox en panne : on garde ce qu'on a
            print(f"telemetrie {uid} : {e}")
    TELE_PATH.parent.mkdir(parents=True, exist_ok=True)
    TELE_PATH.write_text(json.dumps(tele, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"telemetrie : {sum(len(d) for d in tele.values())} jour(s)")


def _int(x):
    return int(x) if x not in ("", None) else None


def build() -> None:
    cfg = rs.load_config()
    meta = load_games()
    detail = rs.load_detail()
    snaps: dict[int, list] = {}
    if CSV_PATH.exists():
        with CSV_PATH.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
                snaps.setdefault(int(r["universe_id"]), []).append(
                    [int(r["ts"]), _int(r["playing"]), _int(r["visits"]), _int(r["favorites"]),
                     _int(r["up"]), _int(r["down"])])
    tele = json.loads(TELE_PATH.read_text(encoding="utf-8")) if TELE_PATH.exists() else {}
    cutoff = int(time.time()) - FULL_RES_DAYS * 86400
    last = 0
    out = []
    for g in cfg["games"]:
        if g.get("hidden"):
            continue  # toujours releve, mais pas affiche
        uid = g["universeId"]
        rows = sorted(snaps.get(uid, []))
        if rows:
            last = max(last, rows[-1][0])
        thin, seen = [], set()
        for r in rows:  # vieux releves : un par heure
            if r[0] < cutoff:
                h = r[0] // 3600
                if h in seen:
                    continue
                seen.add(h)
            thin.append(r)
        m = meta.get(uid, {})
        out.append({
            "universeId": uid, "label": g["label"], "mine": bool(g.get("mine")),
            "name": m.get("name"), "creator": m.get("creator"), "placeId": m.get("place_id"),
            "icon": m.get("icon_url"), "available": m.get("available"), "created": m.get("created"),
            "snapshots": thin, "analytics": {}, "benchmarks": {},
            "detail": detail.get(str(uid)),
        })
        if g.get("mine") and tele.get(str(uid)):
            out[-1]["telemetry"] = tele[str(uid)]
    data = {"games": out, "lastCollect": last or None, "lastAnalytics": None,
            "collectEvery": 15, "now": int(time.time()), "static": True}
    DOCS.mkdir(exist_ok=True)
    (DOCS / "data.json").write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    shutil.copyfile(ROOT / "dashboard.html", DOCS / "index.html")
    (DOCS / ".nojekyll").write_text("", encoding="utf-8")
    print(f"site : docs/ ({sum(len(g['snapshots']) for g in out)} points)")


def export(dest: str) -> None:
    """Prepare un dossier pret a envoyer sur GitHub, avec l'historique local."""
    d = Path(dest).resolve()
    if d.exists():
        shutil.rmtree(d)
    (d / "data").mkdir(parents=True)
    (d / ".github" / "workflows").mkdir(parents=True)
    for name in ("robstats.py", "gh.py", "config.json", "analytics.json", "dashboard.html"):
        shutil.copyfile(ROOT / name, d / name)
    (d / ".github" / "workflows" / "collect.yml").write_text(WORKFLOW, encoding="utf-8")
    (d / "README.md").write_text(README, encoding="utf-8")
    (d / ".gitignore").write_text(".env\n*.db\n__pycache__/\nimports/\n", encoding="utf-8")
    con = sqlite3.connect(rs.DB_PATH)
    with (d / "data" / "snapshots.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(FIELDS)
        w.writerows(con.execute("SELECT ts, universe_id, playing, visits, favorites, up, down "
                                "FROM snapshots ORDER BY ts, universe_id"))
    meta = {str(r[0]): {"place_id": r[1], "name": r[2], "creator": r[3], "created": r[4],
                        "icon_url": r[5], "available": r[6]}
            for r in con.execute("SELECT universe_id, place_id, name, creator, created, icon_url, available FROM games")}
    (d / "data" / "games.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    con.close()
    # construire docs/ dans le dossier exporte
    import subprocess
    subprocess.run([sys.executable, str(d / "gh.py"), "build"], cwd=d, check=True)
    print(f"dossier pret : {d}")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "collect":
        collect()
    elif cmd == "build":
        build()
    elif cmd == "export" and len(sys.argv) > 2:
        export(sys.argv[2])
    else:
        sys.exit(__doc__)
