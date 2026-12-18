from collections import deque
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "kis_kalkani.db"
YERLESIMLER_PATH = BASE_DIR / "yerlesimler.json"
YOLLAR_PATH = BASE_DIR / "yollar.json"
S1_KAPATMA_PATH = BASE_DIR / "S1_kapatma_listesi.json"

GECERLI_DURUMLAR = {"acik", "riskli", "kapali"}

app = FastAPI(title="Kış Kalkanı v3.0 — Bitlis AKOM Kriz & Operasyon Merkezi")


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db_and_seed() -> None:
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS yerlesimler (
            id TEXT PRIMARY KEY,
            ad TEXT NOT NULL,
            tur TEXT NOT NULL,
            ilce TEXT NOT NULL,
            rakim_m INTEGER NOT NULL,
            lat REAL NOT NULL,
            lon REAL NOT NULL,
            hastane INTEGER NOT NULL DEFAULT 0,
            nufus INTEGER
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS yollar (
            id TEXT PRIMARY KEY,
            baslangic TEXT NOT NULL,
            bitis TEXT NOT NULL,
            uzunluk_km REAL NOT NULL,
            tip TEXT NOT NULL,
            en_yuksek_rakim_m INTEGER NOT NULL,
            hava_bolgesi TEXT NOT NULL,
            durum TEXT NOT NULL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS yol_durum_gecmisi (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            yol_id TEXT NOT NULL,
            kim TEXT NOT NULL,
            ne_zaman TEXT NOT NULL,
            eski_durum TEXT NOT NULL,
            yeni_durum TEXT NOT NULL,
            gerekce TEXT NOT NULL
        )
    """)

    cur.execute("SELECT COUNT(*) AS cnt FROM yerlesimler")
    if cur.fetchone()["cnt"] == 0 and YERLESIMLER_PATH.exists():
        data = json.loads(YERLESIMLER_PATH.read_text(encoding="utf-8"))
        for m in data.get("merkezler", []):
            cur.execute(
                """
                INSERT OR IGNORE INTO yerlesimler
                (id, ad, tur, ilce, rakim_m, lat, lon, hastane, nufus)
                VALUES (?, ?, 'merkez', ?, ?, ?, ?, ?, ?)
                """,
                (
                    m["id"],
                    m["ad"],
                    m["ilce"],
                    m["rakim_m"],
                    m["lat"],
                    m["lon"],
                    1 if m.get("hastane") else 0,
                    m.get("nufus"),
                ),
            )
        for k in data.get("koyler", []):
            cur.execute(
                """
                INSERT OR IGNORE INTO yerlesimler
                (id, ad, tur, ilce, rakim_m, lat, lon, hastane, nufus)
                VALUES (?, ?, 'koy', ?, ?, ?, ?, ?, ?)
                """,
                (
                    k["id"],
                    k["ad"],
                    k["ilce"],
                    k["rakim_m"],
                    k["lat"],
                    k["lon"],
                    1 if k.get("hastane") else 0,
                    k.get("nufus"),
                ),
            )

    cur.execute("SELECT COUNT(*) AS cnt FROM yollar")
    if cur.fetchone()["cnt"] == 0 and YOLLAR_PATH.exists():
        yollar_data = json.loads(YOLLAR_PATH.read_text(encoding="utf-8"))
        for y in yollar_data:
            cur.execute(
                """
                INSERT OR IGNORE INTO yollar
                (id, baslangic, bitis, uzunluk_km, tip, en_yuksek_rakim_m, hava_bolgesi, durum)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    y["id"],
                    y["baslangic"],
                    y["bitis"],
                    y["uzunluk_km"],
                    y["tip"],
                    y["en_yuksek_rakim_m"],
                    y["hava_bolgesi"],
                    y["durum"],
                ),
            )

    conn.commit()
    conn.close()


def hesapla_en_kisa_hastane_rotasi(baslangic_id: str, y_map: dict, yollar: list) -> dict:
    """Açık/riskli yollar üzerinden en yakın hastaneye (BFS / Dijkstra benzeri km bazlı) rota bul."""
    import heapq

    hastaneler = {
        yid for yid, y in y_map.items() if y["tur"] == "merkez" or bool(y["hastane"])
    }
    if baslangic_id in hastaneler:
        return {"ulasim": True, "hedef": baslangic_id, "mesafe_km": 0, "yollar": [], "dugumler": [baslangic_id]}

    adj = {yid: [] for yid in y_map}
    for yol in yollar:
        if yol["durum"] != "kapali":
            a, b = yol["baslangic"], yol["bitis"]
            if a in adj and b in adj:
                adj[a].append((b, float(yol["uzunluk_km"]), yol["id"], yol["durum"]))
                adj[b].append((a, float(yol["uzunluk_km"]), yol["id"], yol["durum"]))

    pq = [(0.0, baslangic_id, [baslangic_id], [])]
    visited = {}

    while pq:
        dist, curr, nodes, edges = heapq.heappop(pq)
        if curr in visited and visited[curr] <= dist:
            continue
        visited[curr] = dist

        if curr in hastaneler:
            return {
                "ulasim": True,
                "hedef": curr,
                "hedef_ad": y_map[curr]["ad"],
                "mesafe_km": round(dist, 1),
                "yollar": edges,
                "dugumler": nodes,
            }

        for nxt, w, edge_id, durum in adj.get(curr, []):
            nd = dist + w
            if nxt not in visited or nd < visited[nxt]:
                heapq.heappush(pq, (nd, nxt, nodes + [nxt], edges + [edge_id]))

    return {"ulasim": False, "hedef": None, "mesafe_km": None, "yollar": [], "dugumler": []}


def hesapla_hastane_erisim_analizi(conn: sqlite3.Connection) -> dict:
    yerlesimler = [dict(r) for r in conn.execute("SELECT * FROM yerlesimler").fetchall()]
    yollar = [dict(r) for r in conn.execute("SELECT * FROM yollar").fetchall()]

    y_map = {y["id"]: y for y in yerlesimler}
    hastane_kaynaklari = {
        y["id"] for y in yerlesimler if y["tur"] == "merkez" or bool(y["hastane"])
    }

    adj = {yid: [] for yid in y_map}
    for yol in yollar:
        if yol["durum"] != "kapali":
            a, b = yol["baslangic"], yol["bitis"]
            if a in adj and b in adj:
                adj[a].append(b)
                adj[b].append(a)

    ulasilabilen = set(hastane_kaynaklari)
    q = deque(hastane_kaynaklari)
    while q:
        curr = q.popleft()
        for nxt in adj.get(curr, []):
            if nxt not in ulasilabilen:
                ulasilabilen.add(nxt)
                q.append(nxt)

    izole_koyler = []
    for y in yerlesimler:
        if y["tur"] == "koy" and y["id"] not in ulasilabilen:
            izole_koyler.append(y)

    izole_koyler.sort(key=lambda x: x["id"])
    toplam_izole_nufus = sum(int(k["nufus"] or 0) for k in izole_koyler)

    durum_sayilari = {
        "acik": sum(1 for y in yollar if y["durum"] == "acik"),
        "riskli": sum(1 for y in yollar if y["durum"] == "riskli"),
        "kapali": sum(1 for y in yollar if y["durum"] == "kapali"),
    }

    # Kritik yol analizi: Açık/riskli bir yol kapatıldığında kaç köy izole olur?
    kritik_yollar = []
    for yol in yollar:
        if yol["durum"] == "kapali":
            continue
        adj_sim = {yid: [] for yid in y_map}
        for y2 in yollar:
            if y2["durum"] != "kapali" and y2["id"] != yol["id"]:
                a, b = y2["baslangic"], y2["bitis"]
                if a in adj_sim and b in adj_sim:
                    adj_sim[a].append(b)
                    adj_sim[b].append(a)
        u_sim = set(hastane_kaynaklari)
        q_sim = deque(hastane_kaynaklari)
        while q_sim:
            c = q_sim.popleft()
            for n in adj_sim.get(c, []):
                if n not in u_sim:
                    u_sim.add(n)
                    q_sim.append(n)
        yeni_izole = [
            y for y in yerlesimler
            if y["tur"] == "koy" and y["id"] in ulasilabilen and y["id"] not in u_sim
        ]
        if yeni_izole:
            kritik_yollar.append({
                "id": yol["id"],
                "guzergah": f"{yol['baslangic']} ↔ {yol['bitis']}",
                "etkilenen_koy_sayisi": len(yeni_izole),
                "etkilenen_nufus": sum(int(k["nufus"] or 0) for k in yeni_izole),
                "etkilenen_koyler": [f"{k['id']} {k['ad']}" for k in yeni_izole],
            })

    kritik_yollar.sort(key=lambda x: (-x["etkilenen_nufus"], x["id"]))

    return {
        "izole_koy_sayisi": len(izole_koyler),
        "toplam_izole_nufus": toplam_izole_nufus,
        "izole_koyler": izole_koyler,
        "toplam_yerlesim": len(yerlesimler),
        "toplam_yol": len(yollar),
        "yol_durumlari": durum_sayilari,
        "kritik_yollar": kritik_yollar[:6],
    }


@app.on_event("startup")
def on_startup() -> None:
    init_db_and_seed()


class DurumGuncelleIstegi(BaseModel):
    durum: str
    kim: str = "Yetkili"
    gerekce: str = "Saha bildirimi"


@app.get("/api/analiz/hastane-erisim")
def get_hastane_erisim_analizi():
    conn = get_db()
    sonuc = hesapla_hastane_erisim_analizi(conn)
    conn.close()
    return sonuc


@app.get("/api/analiz/rota/{yerlesim_id}")
def get_en_kisa_rota(yerlesim_id: str):
    conn = get_db()
    yerlesimler = [dict(r) for r in conn.execute("SELECT * FROM yerlesimler").fetchall()]
    yollar = [dict(r) for r in conn.execute("SELECT * FROM yollar").fetchall()]
    conn.close()

    y_map = {y["id"]: y for y in yerlesimler}
    if yerlesim_id not in y_map:
        raise HTTPException(status_code=404, detail="Yerleşim bulunamadı")

    return hesapla_en_kisa_hastane_rotasi(yerlesim_id, y_map, yollar)


@app.post("/api/operasyon/s1-kapatma-uygula")
def apply_s1_closure():
    if not S1_KAPATMA_PATH.exists():
        raise HTTPException(status_code=404, detail="S1_kapatma_listesi.json bulunamadı")

    data = json.loads(S1_KAPATMA_PATH.read_text(encoding="utf-8"))
    kapatilan = set(data.get("kapatilan_yollar", []))
    kaynak = data.get("kaynak", "S1 Fırtına Uyarısı")
    zaman = datetime.now(timezone.utc).isoformat()

    conn = get_db()
    guncellenen = []
    for yol_id in sorted(kapatilan):
        yol = conn.execute("SELECT * FROM yollar WHERE id = ?", (yol_id,)).fetchone()
        if yol and yol["durum"] != "kapali":
            eski = yol["durum"]
            conn.execute("UPDATE yollar SET durum = 'kapali' WHERE id = ?", (yol_id,))
            conn.execute(
                """
                INSERT INTO yol_durum_gecmisi
                (yol_id, kim, ne_zaman, eski_durum, yeni_durum, gerekce)
                VALUES (?, ?, ?, ?, 'kapali', ?)
                """,
                (yol_id, "AKOM / S1 Otomatik", zaman, eski, kaynak),
            )
            guncellenen.append(yol_id)

    conn.commit()
    analiz = hesapla_hastane_erisim_analizi(conn)
    conn.close()
    return {
        "kapatma_listesi": sorted(kapatilan),
        "yeni_kapatilanlar": guncellenen,
        "analiz": analiz,
    }


@app.post("/api/operasyon/s1-sifirla")
def reset_to_json():
    if not YOLLAR_PATH.exists():
        raise HTTPException(status_code=404, detail="yollar.json bulunamadı")

    yollar_data = json.loads(YOLLAR_PATH.read_text(encoding="utf-8"))
    zaman = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    for y in yollar_data:
        conn.execute("UPDATE yollar SET durum = ? WHERE id = ?", (y["durum"], y["id"]))
    conn.execute(
        """
        INSERT INTO yol_durum_gecmisi
        (yol_id, kim, ne_zaman, eski_durum, yeni_durum, gerekce)
        VALUES ('TÜMÜ', 'Sistem', ?, '-', 'varsayilan', 'yollar.json durumuna sıfırlandı')
        """,
        (zaman,),
    )
    conn.commit()
    analiz = hesapla_hastane_erisim_analizi(conn)
    conn.close()
    return {"mesaj": "Yollar yollar.json durumuna sıfırlandı", "analiz": analiz}


@app.get("/api/yerlesimler")
def list_yerlesimler(
    ilce: Optional[str] = None,
    sort_by: str = Query("ad", pattern="^(ad|rakim_m|nufus|ilce)$"),
    order: str = Query("asc", pattern="^(asc|desc)$"),
):
    conn = get_db()
    sql = "SELECT * FROM yerlesimler WHERE 1=1"
    params = []

    if ilce and ilce != "Tümü":
        sql += " AND ilce = ?"
        params.append(ilce)

    if sort_by == "nufus":
        sql += f" ORDER BY (nufus IS NULL) ASC, nufus {order.upper()}, ad ASC"
    else:
        sql += f" ORDER BY {sort_by} {order.upper()}, ad ASC"

    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    conn.close()
    return rows


@app.get("/api/yerlesimler/{yerlesim_id}")
def get_yerlesim_detay(yerlesim_id: str):
    conn = get_db()
    yerlesim = conn.execute(
        "SELECT * FROM yerlesimler WHERE id = ?", (yerlesim_id,)
    ).fetchone()
    if not yerlesim:
        conn.close()
        raise HTTPException(status_code=404, detail="Yerleşim bulunamadı")

    yollar = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM yollar WHERE baslangic = ? OR bitis = ?",
            (yerlesim_id, yerlesim_id),
        ).fetchall()
    ]

    komsu_idler = []
    for y in yollar:
        komsu_id = y["bitis"] if y["baslangic"] == yerlesim_id else y["baslangic"]
        if komsu_id not in komsu_idler:
            komsu_idler.append(komsu_id)

    komsular = []
    for kid in komsu_idler:
        k = conn.execute("SELECT * FROM yerlesimler WHERE id = ?", (kid,)).fetchone()
        if k:
            komsular.append(dict(k))

    conn.close()
    return {
        "yerlesim": dict(yerlesim),
        "bagli_yollar": yollar,
        "komsu_yerlesimler": komsular,
    }


@app.get("/api/yollar")
def list_yollar(
    durum: Optional[str] = None,
    tip: Optional[str] = None,
    hava_bolgesi: Optional[str] = None,
):
    if durum and durum != "Tümü" and durum not in GECERLI_DURUMLAR:
        raise HTTPException(status_code=400, detail="Geçersiz durum değeri")

    conn = get_db()
    sql = "SELECT * FROM yollar WHERE 1=1"
    params = []

    if durum and durum != "Tümü":
        sql += " AND durum = ?"
        params.append(durum)
    if tip and tip != "Tümü":
        sql += " AND tip = ?"
        params.append(tip)
    if hava_bolgesi and hava_bolgesi != "Tümü":
        sql += " AND hava_bolgesi = ?"
        params.append(hava_bolgesi)

    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    conn.close()
    return rows


@app.patch("/api/yollar/{yol_id}/durum")
def update_yol_durum(yol_id: str, body: DurumGuncelleIstegi):
    if body.durum not in GECERLI_DURUMLAR:
        raise HTTPException(
            status_code=400,
            detail="Geçersiz durum değeri. İzin verilenler: acik, riskli, kapali",
        )

    conn = get_db()
    yol = conn.execute("SELECT * FROM yollar WHERE id = ?", (yol_id,)).fetchone()
    if not yol:
        conn.close()
        raise HTTPException(status_code=404, detail="Yol bulunamadı")

    eski_durum = yol["durum"]
    yeni_durum = body.durum
    zaman = datetime.now(timezone.utc).isoformat()

    conn.execute("UPDATE yollar SET durum = ? WHERE id = ?", (yeni_durum, yol_id))
    conn.execute(
        """
        INSERT INTO yol_durum_gecmisi
        (yol_id, kim, ne_zaman, eski_durum, yeni_durum, gerekce)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (yol_id, body.kim, zaman, eski_durum, yeni_durum, body.gerekce),
    )
    conn.commit()
    guncel_yol = dict(
        conn.execute("SELECT * FROM yollar WHERE id = ?", (yol_id,)).fetchone()
    )
    conn.close()
    return {"yol": guncel_yol, "eski_durum": eski_durum, "yeni_durum": yeni_durum}


@app.get("/api/gecmis")
def list_gecmis(yol_id: Optional[str] = None):
    conn = get_db()
    if yol_id:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM yol_durum_gecmisi WHERE yol_id = ? ORDER BY id DESC",
                (yol_id,),
            ).fetchall()
        ]
    else:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM yol_durum_gecmisi ORDER BY id DESC"
            ).fetchall()
        ]
    conn.close()
    return rows


@app.get("/", response_class=HTMLResponse)
def index():
    return """
<!DOCTYPE html>
<html lang="tr">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Kış Kalkanı v3.0 — Bitlis AKOM Kriz & Operasyon Merkezi</title>
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet" />
  <style>
    :root {
      --bg: #070d1a;
      --panel: #0d1526;
      --card: #131f37;
      --card-hover: #1a2946;
      --border: #243554;
      --text: #e2e8f0;
      --muted: #94a3b8;
      --accent: #3b82f6;
      --ok: #22c55e;
      --warn: #f59e0b;
      --danger: #ef4444;
    }
    * { box-sizing: border-box; }
    body {
      font-family: 'Inter', 'Segoe UI', Arial, sans-serif;
      margin: 0;
      display: grid;
      grid-template-columns: 1.5fr 1fr;
      height: 100vh;
      background: var(--bg);
      color: var(--text);
      overflow: hidden;
    }
    #map-wrap { position: relative; width: 100%; height: 100vh; }
    #map { width: 100%; height: 100%; background: #0a101d; }
    .dark-map-tiles {
      filter: invert(100%) hue-rotate(180deg) brightness(92%) contrast(98%) saturate(85%);
    }

    .map-overlay-top {
      position: absolute;
      top: 14px;
      left: 14px;
      right: 14px;
      z-index: 999;
      display: flex;
      justify-content: space-between;
      align-items: center;
      pointer-events: none;
    }
    .hud-pill {
      pointer-events: auto;
      background: rgba(7, 13, 26, 0.88);
      backdrop-filter: blur(10px);
      border: 1px solid var(--border);
      border-radius: 999px;
      padding: 6px 14px;
      font-size: 12px;
      display: flex;
      align-items: center;
      gap: 10px;
      box-shadow: 0 8px 24px rgba(0,0,0,0.45);
    }
    .live-dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--ok);
      box-shadow: 0 0 0 0 rgba(34, 197, 94, 0.7);
      animation: pulse 1.8s infinite;
    }
    @keyframes pulse {
      0% { box-shadow: 0 0 0 0 rgba(34, 197, 94, 0.7); }
      70% { box-shadow: 0 0 0 8px rgba(34, 197, 94, 0); }
      100% { box-shadow: 0 0 0 0 rgba(34, 197, 94, 0); }
    }
    .map-controls {
      pointer-events: auto;
      display: flex;
      gap: 6px;
    }
    .map-btn {
      background: rgba(7, 13, 26, 0.88);
      border: 1px solid var(--border);
      color: var(--text);
      border-radius: 8px;
      padding: 6px 10px;
      font-size: 11.5px;
      font-weight: 600;
      cursor: pointer;
    }
    .map-btn:hover { background: var(--card); }

    .legend {
      position: absolute;
      bottom: 22px;
      left: 14px;
      z-index: 999;
      background: rgba(7, 13, 26, 0.9);
      backdrop-filter: blur(10px);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 10px 14px;
      font-size: 11.5px;
      line-height: 1.7;
      box-shadow: 0 10px 28px rgba(0,0,0,0.5);
    }
    .legend-line {
      display: inline-block;
      width: 16px;
      height: 4px;
      border-radius: 2px;
      margin-right: 7px;
      vertical-align: middle;
    }

    #panel {
      display: flex;
      flex-direction: column;
      height: 100vh;
      background: var(--panel);
      border-left: 1px solid var(--border);
      overflow-y: auto;
      padding: 14px;
      gap: 10px;
    }
    .topbar {
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .topbar h1 { margin: 0; font-size: 17px; font-weight: 800; letter-spacing: -0.2px; }
    .topbar p { margin: 2px 0 0 0; font-size: 11px; color: var(--muted); }
    .ver-badge {
      background: linear-gradient(135deg, #2563eb, #0ea5e9);
      color: #fff;
      font-size: 11px;
      font-weight: 800;
      padding: 4px 10px;
      border-radius: 999px;
      letter-spacing: 0.4px;
    }

    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 8px;
    }
    .kpi {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 9px 10px;
      transition: transform 0.15s ease;
    }
    .kpi:hover { transform: translateY(-1px); }
    .kpi .lbl { font-size: 10.5px; color: var(--muted); font-weight: 600; text-transform: uppercase; }
    .kpi .val { font-size: 19px; font-weight: 800; margin-top: 2px; }
    .kpi.danger { border-color: rgba(239, 68, 68, 0.55); background: rgba(127, 29, 29, 0.25); }
    .kpi.danger .val { color: #fca5a5; }
    .kpi.ok .val { color: #86efac; }

    .alert-box {
      background: rgba(127, 29, 29, 0.22);
      border: 1px solid rgba(239, 68, 68, 0.7);
      border-radius: 10px;
      padding: 10px 12px;
      font-size: 12px;
    }
    .alert-box.ok {
      background: rgba(20, 83, 45, 0.25);
      border-color: rgba(34, 197, 94, 0.65);
      color: #bbf7d0;
    }
    .chip-list { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
    .chip {
      background: rgba(127, 29, 29, 0.7);
      border: 1px solid #f87171;
      color: #fee2e2;
      padding: 3px 9px;
      border-radius: 6px;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
    }
    .chip:hover { background: #991b1b; }

    .tabs {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 6px;
      background: #0a101d;
      padding: 4px;
      border-radius: 10px;
      border: 1px solid var(--border);
    }
    .tab-btn {
      background: transparent;
      border: none;
      color: var(--muted);
      padding: 7px 6px;
      border-radius: 7px;
      font-size: 11.5px;
      font-weight: 600;
      cursor: pointer;
      transition: all 0.15s ease;
    }
    .tab-btn.active {
      background: var(--card);
      color: #fff;
      box-shadow: 0 2px 8px rgba(0,0,0,0.35);
    }
    .tab-pane { display: none; }
    .tab-pane.active { display: block; }

    .box {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 12px;
      margin-bottom: 10px;
    }
    .box h3 { margin: 0 0 8px 0; font-size: 13px; font-weight: 700; color: #f8fafc; }

    .controls-row { display: flex; flex-wrap: wrap; gap: 5px; margin-bottom: 8px; }
    select, input, button {
      padding: 6px 8px;
      border-radius: 7px;
      border: 1px solid var(--border);
      background: #0a101d;
      color: var(--text);
      font-size: 12px;
      font-family: inherit;
    }
    button.primary { background: #2563eb; border-color: #3b82f6; font-weight: 600; cursor: pointer; }
    button.primary:hover { background: #1d4ed8; }
    button.warn { background: #b91c1c; border-color: #ef4444; font-weight: 600; cursor: pointer; }
    button.warn:hover { background: #991b1c; }
    button.ghost { background: #1e293b; border-color: #334155; font-weight: 600; cursor: pointer; }
    button.ghost:hover { background: #334155; }

    .list-scroll { max-height: 220px; overflow-y: auto; }
    .row-item {
      padding: 7px 9px;
      border-bottom: 1px solid rgba(36, 53, 84, 0.7);
      cursor: pointer;
      font-size: 12px;
      border-radius: 6px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 6px;
    }
    .row-item:hover { background: var(--card-hover); }
    .badge { padding: 2px 7px; border-radius: 5px; color: #fff; font-size: 10.5px; font-weight: 700; text-transform: uppercase; }
    .acik { background: #15803d; }
    .riskli { background: #b45309; }
    .kapali { background: #b91c1c; }

    .detay-card {
      margin-top: 8px;
      font-size: 12px;
      background: #0a101d;
      border: 1px solid var(--border);
      padding: 10px;
      border-radius: 8px;
      line-height: 1.6;
    }

    .kritik-item {
      background: rgba(180, 83, 9, 0.14);
      border: 1px solid rgba(245, 158, 11, 0.45);
      border-radius: 8px;
      padding: 8px 10px;
      margin-bottom: 6px;
      font-size: 11.5px;
      cursor: pointer;
    }
    .kritik-item:hover { background: rgba(180, 83, 9, 0.25); }

    #toast-container {
      position: fixed;
      bottom: 18px;
      right: 18px;
      z-index: 2000;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .toast {
      background: #131f37;
      border: 1px solid #3b82f6;
      color: #f8fafc;
      padding: 10px 14px;
      border-radius: 10px;
      font-size: 12.5px;
      font-weight: 600;
      box-shadow: 0 12px 30px rgba(0,0,0,0.55);
      min-width: 240px;
    }
    .toast.err { border-color: #ef4444; background: #450a0a; color: #fecaca; }
    .toast.ok { border-color: #22c55e; background: #052e16; color: #bbf7d0; }
  </style>
</head>
<body>
  <div id="map-wrap">
    <div class="map-overlay-top">
      <div class="hud-pill">
        <span class="live-dot"></span>
        <span><b>Bitlis AKOM</b> • Canlı Yol & Hastane Erişim Ağı</span>
        <span id="hudSaat" style="color:#94a3b8; font-weight:600;">--:--:--</span>
      </div>
      <div class="map-controls">
        <button class="map-btn" onclick="temayıDegistir()" id="temaBtn">☀️ Açık Harita</button>
        <button class="map-btn" onclick="haritayiSigdir()">🧭 Tümünü Gör</button>
      </div>
    </div>

    <div id="map"></div>

    <div class="legend">
      <div><span class="legend-line" style="background:#22c55e;"></span>Açık Yol (<code>acik</code>)</div>
      <div><span class="legend-line" style="background:#f59e0b;"></span>Riskli Yol (<code>riskli</code> — geçilebilir)</div>
      <div><span class="legend-line" style="background:#ef4444;"></span>Kapalı Yol (<code>kapali</code> — geçilemez)</div>
      <div><span class="legend-line" style="background:#38bdf8;"></span>En Kısa Hastane Rotası (vurgulu)</div>
      <div style="margin-top:3px; color:#93c5fd;">● Mavi: Hastane &nbsp; | &nbsp; ● Kırmızı: İzole Köy</div>
    </div>
  </div>

  <div id="panel">
    <div class="topbar">
      <div>
        <h1>Kış Kalkanı — Kriz Merkezi</h1>
        <p>Gerçek zamanlı hastane erişimi, kritik yol ve S1 fırtına simülasyonu</p>
      </div>
      <span class="ver-badge">v3.0</span>
    </div>

    <div class="kpi-grid">
      <div class="kpi danger">
        <div class="lbl">İzole Köy</div>
        <div class="val" id="kpiIzoleKoy">-</div>
      </div>
      <div class="kpi danger">
        <div class="lbl">İzole Nüfus</div>
        <div class="val" id="kpiIzoleNufus">-</div>
      </div>
      <div class="kpi">
        <div class="lbl">Kapalı Yol</div>
        <div class="val" id="kpiKapaliYol">-</div>
      </div>
      <div class="kpi ok">
        <div class="lbl">Açık / Riskli</div>
        <div class="val" id="kpiAcikRiskli">-</div>
      </div>
    </div>

    <div id="izoleUyariBox" class="alert-box">Hastane erişim analizi yükleniyor...</div>

    <div class="tabs">
      <button class="tab-btn active" onclick="sekmeAc('yerlesimler', this)">Yerleşimler</button>
      <button class="tab-btn" onclick="sekmeAc('yollar', this)">Yollar</button>
      <button class="tab-btn" onclick="sekmeAc('kritik', this)">Kritik Risk</button>
      <button class="tab-btn" onclick="sekmeAc('gecmis', this)">Geçmiş</button>
    </div>

    <!-- SEKME 1: YERLEŞİMLER -->
    <div id="tab-yerlesimler" class="tab-pane active">
      <div class="box">
        <h3>Yerleşimler & En Kısa Hastane Rotası</h3>
        <div class="controls-row">
          <select id="ilceFilter">
            <option value="Tümü">Tüm İlçeler</option>
            <option value="Merkez">Merkez</option>
            <option value="Tatvan">Tatvan</option>
            <option value="Ahlat">Ahlat</option>
            <option value="Adilcevaz">Adilcevaz</option>
            <option value="Hizan">Hizan</option>
            <option value="Mutki">Mutki</option>
            <option value="Güroymak">Güroymak</option>
          </select>
          <select id="sortBy">
            <option value="ad">İsme göre</option>
            <option value="rakim_m">Rakıma göre</option>
            <option value="nufus">Nüfusa göre</option>
          </select>
          <select id="order">
            <option value="asc">Artan</option>
            <option value="desc">Azalan</option>
          </select>
        </div>
        <div id="yerlesimListe" class="list-scroll"></div>
        <div id="yerlesimDetay" class="detay-card">Bir yerleşime tıklayın — otomatik en kısa hastane rotası çizilir.</div>
      </div>
    </div>

    <!-- SEKME 2: YOLLAR -->
    <div id="tab-yollar" class="tab-pane">
      <div class="box">
        <h3>Yol Ağı & S1 Senaryosu</h3>
        <div class="controls-row">
          <select id="yolDurumFilter">
            <option value="Tümü">Tüm Durumlar</option>
            <option value="acik">acik</option>
            <option value="riskli">riskli</option>
            <option value="kapali">kapali</option>
          </select>
          <select id="yolTipFilter">
            <option value="Tümü">Tüm Tipler</option>
            <option value="asfalt">asfalt</option>
            <option value="stabilize">stabilize</option>
            <option value="toprak">toprak</option>
          </select>
          <select id="yolBolgeFilter">
            <option value="Tümü">Tüm Bölgeler</option>
            <option value="Merkez">Merkez</option>
            <option value="Tatvan">Tatvan</option>
            <option value="Ahlat">Ahlat</option>
            <option value="Adilcevaz">Adilcevaz</option>
            <option value="Hizan">Hizan</option>
            <option value="Mutki">Mutki</option>
            <option value="Güroymak">Güroymak</option>
          </select>
        </div>
        <div class="controls-row">
          <button class="warn" onclick="s1KapatmaUygula()">❄️ S1 Kapatma Uygula</button>
          <button class="ghost" onclick="s1Sifirla()">↺ JSON'a Sıfırla</button>
        </div>
        <div id="yolListe" class="list-scroll" style="max-height:175px;"></div>
      </div>

      <div class="box">
        <h3>Yol Durumu Güncelle (PATCH & 400 Testi)</h3>
        <div class="controls-row">
          <input id="seciliYolId" placeholder="Yol ID (Y01)" size="9" />
          <select id="yeniDurum">
            <option value="acik">acik</option>
            <option value="riskli">riskli</option>
            <option value="kapali">kapali</option>
            <option value="gecersiz">gecersiz (400 test)</option>
          </select>
        </div>
        <div class="controls-row">
          <input id="kimInput" placeholder="Kim" value="Nöbetçi Operatör" size="14" />
          <input id="gerekceInput" placeholder="Gerekçe" value="Tipi / buzlanma" size="16" />
          <button class="primary" onclick="durumGuncelle()">Kaydet</button>
        </div>
      </div>
    </div>

    <!-- SEKME 3: KRİTİK RİSK -->
    <div id="tab-kritik" class="tab-pane">
      <div class="box">
        <h3>Tek Nokta Arıza / Kritik Yol Analizi</h3>
        <p style="margin:0 0 8px 0; font-size:11.5px; color:var(--muted);">
          Aşağıdaki açık/riskli yollardan biri daha kapanırsa yeni köyler hastaneden izole olur. Tıklayarak yolu seçebilirsin:
        </p>
        <div id="kritikYolListe"></div>
      </div>
    </div>

    <!-- SEKME 4: GEÇMİŞ -->
    <div id="tab-gecmis" class="tab-pane">
      <div class="box">
        <h3>Değişiklik Kayıtları (Audit Log)</h3>
        <div id="gecmisListe" class="list-scroll" style="max-height:360px;"></div>
      </div>
    </div>
  </div>

  <div id="toast-container"></div>

  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  <script>
    const map = L.map('map', { zoomControl: false }).setView([38.48, 42.25], 9);
    L.control.zoom({ position: 'bottomright' }).addTo(map);

    let koyuHarita = true;
    const darkTiles = L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      attribution: '&copy; OpenStreetMap',
      className: 'dark-map-tiles'
    });
    const lightTiles = L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      attribution: '&copy; OpenStreetMap'
    });
    darkTiles.addTo(map);

    let layerGroup = L.layerGroup().addTo(map);
    let rotaGroup = L.layerGroup().addTo(map);
    let tumYerlesimler = {};
    let izoleIdSet = new Set();
    const rotaCache = {};
    const renkHaritasi = { acik: '#22c55e', riskli: '#f59e0b', kapali: '#ef4444' };

    setInterval(() => {
      document.getElementById('hudSaat').textContent = new Date().toLocaleTimeString('tr-TR');
    }, 1000);

    function toast(msg, tip = 'info') {
      const c = document.getElementById('toast-container');
      const el = document.createElement('div');
      el.className = `toast ${tip}`;
      el.textContent = msg;
      c.appendChild(el);
      setTimeout(() => el.remove(), 3500);
    }

    function sekmeAc(ad, btn) {
      document.querySelectorAll('.tab-pane').forEach(p => p.classList.remove('active'));
      document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
      document.getElementById(`tab-${ad}`).classList.add('active');
      btn.classList.add('active');
    }

    function temayıDegistir() {
      if (koyuHarita) {
        map.removeLayer(darkTiles);
        lightTiles.addTo(map);
        document.getElementById('temaBtn').textContent = '🌙 Koyu Harita';
      } else {
        map.removeLayer(lightTiles);
        darkTiles.addTo(map);
        document.getElementById('temaBtn').textContent = '☀️ Açık Harita';
      }
      koyuHarita = !koyuHarita;
    }

    function haritayiSigdir() {
      rotaGroup.clearLayers();
      map.setView([38.48, 42.25], 9);
    }

    async function yukleHepsi() {
      const yRes = await fetch('/api/yerlesimler');
      const yList = await yRes.json();
      tumYerlesimler = {};
      yList.forEach(y => tumYerlesimler[y.id] = y);

      await yukleAnaliz();
      await yukleFiltreliYerlesimler();
      await yukleFiltreliYollar();
      await yukleGecmis();
    }

    async function yukleAnaliz() {
      const res = await fetch('/api/analiz/hastane-erisim');
      const a = await res.json();
      izoleIdSet = new Set(a.izole_koyler.map(k => k.id));

      document.getElementById('kpiIzoleKoy').textContent = a.izole_koy_sayisi;
      document.getElementById('kpiIzoleNufus').textContent = a.toplam_izole_nufus;
      document.getElementById('kpiKapaliYol').textContent = a.yol_durumlari.kapali;
      document.getElementById('kpiAcikRiskli').textContent = `${a.yol_durumlari.acik} / ${a.yol_durumlari.riskli}`;

      const box = document.getElementById('izoleUyariBox');
      if (a.izole_koy_sayisi === 0) {
        box.className = 'alert-box ok';
        box.innerHTML = '<b>✅ Tüm köylerin hastaneye erişimi açık.</b> İzole köy yok.';
      } else {
        box.className = 'alert-box';
        const chips = a.izole_koyler.map(k =>
          `<span class="chip" onclick="odaklanYerlesim('${k.id}')">⚠ ${k.id} ${k.ad} (${k.nufus ?? 0})</span>`
        ).join('');
        box.innerHTML = `
          <div><b>🚨 Hastane Ulaşımı Kesilen Köyler (${a.izole_koy_sayisi}) — Toplam Nüfus: ${a.toplam_izole_nufus}</b></div>
          <div class="chip-list">${chips}</div>
        `;
      }

      const kDiv = document.getElementById('kritikYolListe');
      if (!a.kritik_yollar || a.kritik_yollar.length === 0) {
        kDiv.innerHTML = '<div style="font-size:12px; color:#86efac;">Tek bir yolun kapanmasıyla izole olacak ek köy yok.</div>';
      } else {
        kDiv.innerHTML = a.kritik_yollar.map(k => `
          <div class="kritik-item" onclick="document.getElementById('seciliYolId').value='${k.id}'; toast('${k.id} seçildi', 'info');">
            <b>${k.id}</b> (${k.guzergah}) kapanırsa → <b style="color:#fca5a5;">${k.etkilenen_koy_sayisi} köy (${k.etkilenen_nufus} kişi)</b> izole olur<br/>
            <span style="color:#cbd5e1;">Etkilenen: ${k.etkilenen_koyler.join(', ')}</span>
          </div>
        `).join('');
      }
    }

    async function odaklanYerlesim(id) {
      const y = tumYerlesimler[id];
      if (!y) return;
      map.setView([y.lat, y.lon], 11);
      await detayGoster(id);
    }

    async function yukleFiltreliYerlesimler() {
      const ilce = encodeURIComponent(document.getElementById('ilceFilter').value);
      const sortBy = encodeURIComponent(document.getElementById('sortBy').value);
      const order = encodeURIComponent(document.getElementById('order').value);
      const res = await fetch(`/api/yerlesimler?ilce=${ilce}&sort_by=${sortBy}&order=${order}`);
      const list = await res.json();

      const div = document.getElementById('yerlesimListe');
      div.innerHTML = list.map(y => `
        <div class="row-item" onclick="odaklanYerlesim('${y.id}')">
          <span><b>${y.ad}</b> (${y.id}) • ${y.ilce} • ${y.rakim_m}m • ${y.nufus ?? '-'} kişi</span>
          <span>${y.hastane ? '🏥' : (izoleIdSet.has(y.id) ? '🚨' : '')}</span>
        </div>
      `).join('');
    }

    async function detayGoster(id) {
      const [dRes, rRes] = await Promise.all([
        fetch(`/api/yerlesimler/${id}`),
        fetch(`/api/analiz/rota/${id}`)
      ]);
      const d = await dRes.json();
      const r = await rRes.json();

      rotaGroup.clearLayers();
      let rotaHtml = '';
      if (!r.ulasim) {
        rotaHtml = `<span style="color:#fca5a5;"><b>Hastane Erişimi:</b> YOK (İzole)</span>`;
      } else if (r.mesafe_km === 0) {
        rotaHtml = `<span style="color:#86efac;"><b>Hastane Erişimi:</b> Bu yerleşimde hastane mevcut.</span>`;
      } else {
        rotaHtml = `<span style="color:#7dd3fc;"><b>En Kısa Hastane Rotası:</b> ${r.hedef_ad} (${r.mesafe_km} km) • ${r.dugumler.join(' → ')}</span>`;
        for (let i = 0; i < r.dugumler.length - 1; i++) {
          const a = tumYerlesimler[r.dugumler[i]];
          const b = tumYerlesimler[r.dugumler[i + 1]];
          if (a && b) {
            const pts = await getGercekYolNoktalari(a, b);
            L.polyline(pts, { color: '#38bdf8', weight: 6, opacity: 0.95 }).addTo(rotaGroup);
          }
        }
      }

      const komsuAdlar = d.komsu_yerlesimler.map(k => `${k.ad} (${k.id})`).join(', ') || 'Yok';
      const yolAdlar = d.bagli_yollar.map(y => `${y.id} [${y.durum}]`).join(', ') || 'Yok';
      document.getElementById('yerlesimDetay').innerHTML = `
        <b>${d.yerlesim.ad}</b> (${d.yerlesim.ilce}, ${d.yerlesim.rakim_m}m)<br/>
        ${rotaHtml}<br/>
        <span style="color:#94a3b8;">Bağlı Yollar:</span> ${yolAdlar}<br/>
        <span style="color:#94a3b8;">Komşular:</span> ${komsuAdlar}
      `;
    }

    async function yukleFiltreliYollar() {
      const durum = encodeURIComponent(document.getElementById('yolDurumFilter').value);
      const tip = encodeURIComponent(document.getElementById('yolTipFilter').value);
      const bolge = encodeURIComponent(document.getElementById('yolBolgeFilter').value);
      const res = await fetch(`/api/yollar?durum=${durum}&tip=${tip}&hava_bolgesi=${bolge}`);
      const yollar = await res.json();

      const div = document.getElementById('yolListe');
      div.innerHTML = yollar.map(y => `
        <div class="row-item" onclick="document.getElementById('seciliYolId').value='${y.id}'">
          <span><b>${y.id}</b>: ${y.baslangic} ↔ ${y.bitis} (${y.tip}, ${y.uzunluk_km}km)</span>
          <span class="badge ${y.durum}">${y.durum}</span>
        </div>
      `).join('');

      await cizHarita(yollar);
    }

    async function getGercekYolNoktalari(a, b) {
      const key = `${a.lat},${a.lon}->${b.lat},${b.lon}`;
      if (rotaCache[key]) return rotaCache[key];

      const duzCizgi = [[a.lat, a.lon], [b.lat, b.lon]];
      try {
        const url = `https://router.project-osrm.org/route/v1/driving/${a.lon},${a.lat};${b.lon},${b.lat}?overview=full&geometries=geojson`;
        const resp = await fetch(url);
        if (!resp.ok) {
          rotaCache[key] = duzCizgi;
          return duzCizgi;
        }
        const data = await resp.json();
        const coords = data && data.routes && data.routes[0] && data.routes[0].geometry && data.routes[0].geometry.coordinates;
        if (Array.isArray(coords) && coords.length > 1) {
          const latLngs = coords.map(c => [c[1], c[0]]);
          rotaCache[key] = latLngs;
          return latLngs;
        }
      } catch (e) {}
      rotaCache[key] = duzCizgi;
      return duzCizgi;
    }

    async function cizHarita(yollar) {
      layerGroup.clearLayers();
      for (const y of yollar) {
        const a = tumYerlesimler[y.baslangic];
        const b = tumYerlesimler[y.bitis];
        if (!a || !b) continue;

        const noktalar = await getGercekYolNoktalari(a, b);
        L.polyline(noktalar, {
          color: renkHaritasi[y.durum] || '#94a3b8',
          weight: y.durum === 'kapali' ? 4.5 : 3.5,
          opacity: y.durum === 'kapali' ? 0.95 : 0.85,
          dashArray: y.durum === 'riskli' ? '7, 6' : null
        })
        .bindPopup(`<b>${y.id}</b> (${y.baslangic} ↔ ${y.bitis})<br/>Durum: <b>${y.durum}</b><br/>Tip: ${y.tip}<br/>Uzunluk: ${y.uzunluk_km} km<br/>Max Rakım: ${y.en_yuksek_rakim_m}m`)
        .on('click', () => { document.getElementById('seciliYolId').value = y.id; })
        .addTo(layerGroup);
      }

      Object.values(tumYerlesimler).forEach(y => {
        const izole = izoleIdSet.has(y.id);
        L.circleMarker([y.lat, y.lon], {
          radius: y.hastane ? 8.5 : (izole ? 7 : 5),
          color: izole ? '#fecaca' : (y.hastane ? '#60a5fa' : '#94a3b8'),
          fillColor: izole ? '#dc2626' : (y.hastane ? '#1d4ed8' : '#1e293b'),
          weight: izole || y.hastane ? 2.5 : 1.5,
          fillOpacity: 0.95
        })
        .bindPopup(`<b>${y.ad} (${y.id})</b><br/>İlçe: ${y.ilce}<br/>Rakım: ${y.rakim_m}m${y.hastane ? '<br/>🏥 Hastane Var' : ''}${izole ? '<br/><b style="color:#dc2626;">⚠ İzole Köy</b>' : ''}`)
        .on('click', () => detayGoster(y.id))
        .addTo(layerGroup);
      });
    }

    async function s1KapatmaUygula() {
      const res = await fetch('/api/operasyon/s1-kapatma-uygula', { method: 'POST' });
      const data = await res.json();
      if (!res.ok) return toast(`Hata (${res.status}): ${data.detail}`, 'err');
      toast('S1 kapatma listesi uygulandı!', 'ok');
      await yukleAnaliz();
      await yukleFiltreliYerlesimler();
      await yukleFiltreliYollar();
      await yukleGecmis();
    }

    async function s1Sifirla() {
      const res = await fetch('/api/operasyon/s1-sifirla', { method: 'POST' });
      const data = await res.json();
      if (!res.ok) return toast(`Hata (${res.status}): ${data.detail}`, 'err');
      rotaGroup.clearLayers();
      toast('Yollar yollar.json durumuna sıfırlandı.', 'info');
      await yukleAnaliz();
      await yukleFiltreliYerlesimler();
      await yukleFiltreliYollar();
      await yukleGecmis();
    }

    async function durumGuncelle() {
      const yolId = document.getElementById('seciliYolId').value.trim();
      const durum = document.getElementById('yeniDurum').value;
      const kim = document.getElementById('kimInput').value.trim();
      const gerekce = document.getElementById('gerekceInput').value.trim();
      if (!yolId) return toast('Lütfen Yol ID girin', 'err');

      const res = await fetch(`/api/yollar/${encodeURIComponent(yolId)}/durum`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ durum, kim, gerekce })
      });
      const data = await res.json();
      if (!res.ok) return toast(`Hata (${res.status}): ${data.detail || 'İşlem başarısız'}`, 'err');
      toast(`${yolId} → ${durum} güncellendi`, 'ok');
      await yukleAnaliz();
      await yukleFiltreliYerlesimler();
      await yukleFiltreliYollar();
      await yukleGecmis();
    }

    async function yukleGecmis() {
      const res = await fetch('/api/gecmis');
      const items = await res.json();
      document.getElementById('gecmisListe').innerHTML = items.length
        ? items.map(g => `
          <div class="row-item" style="display:block;">
            <b>${g.yol_id}</b>: ${g.eski_durum} → <b>${g.yeni_durum}</b><br/>
            <span style="color:#94a3b8; font-size:11px;">${g.kim} • ${g.gerekce} • ${g.ne_zaman}</span>
          </div>
        `).join('')
        : '<div style="font-size:12px; color:#94a3b8;">Henüz değişiklik kaydı yok.</div>';
    }

    ['ilceFilter', 'sortBy', 'order'].forEach(id =>
      document.getElementById(id).addEventListener('change', yukleFiltreliYerlesimler)
    );
    ['yolDurumFilter', 'yolTipFilter', 'yolBolgeFilter'].forEach(id =>
      document.getElementById(id).addEventListener('change', yukleFiltreliYollar)
    );

    yukleHepsi();
  </script>
</body>
</html>
"""