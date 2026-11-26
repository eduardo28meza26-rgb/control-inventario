import base64
import csv
import hashlib
import hmac
import io
import json
import math
import os
import secrets
import shutil
import socket
import sqlite3
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from wsgiref.simple_server import make_server

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "fabrica.db")
LOGO_PATH = os.path.join(BASE_DIR, "logo.png")
# El programa dibuja un logo genérico de demostración.
# Para usar otro, guarda un "logo.png" junto a app.py y pon USE_CUSTOM_LOGO_FILE = True.
LOGO_B64 = ""
SESSIONS = {}

# Hora de Perú (UTC-5, sin horario de verano). SQLite guarda UTC por defecto.
NOW_LIMA = "datetime('now','-5 hours')"

# === EDITAR AQUÍ: Motivos, unidades, categorías de fábrica y logotipo ===
MOTIVOS_ENTRADA = [
    "Avance de Producción",
    "Salida de Producción (Terminado)",
    "Compra / Ingreso Insumos",
    "Devolución",
    "Ajuste +",
]
MOTIVOS_SALIDA = [
    "Venta / Despacho",
    "Entrada a Producción (Consumo)",
    "Merma / Falla",
    "Ajuste -",
]
UNIDADES_FABRICA = ["paquetes", "fardos", "millares", "unidades", "bobinas", "kg"]
CATEGORIAS_FABRICA = ["Producto Terminado", "Insumo / Materia Prima"]

# True = otras computadoras de la red pueden entrar. False = solo esta PC (más seguro).
PERMITIR_OTRAS_PCS = False

# Respaldo automático: se guarda en la carpeta "respaldos" junto a app.py.
# Opcional: escribe aquí una segunda carpeta (USB o OneDrive), por ejemplo r"D:\Respaldos"
CARPETA_RESPALDO_EXTRA = ""
DIAS_A_CONSERVAR = 30

# True = se muestra tu logo.png (guardado junto a app.py). False = logo genérico.
USE_CUSTOM_LOGO_FILE = False

# True = al iniciar, el programa abre solo el navegador.
ABRIR_NAVEGADOR = True
# True = al pulsar "Cerrar sesión" se guarda un respaldo y el programa se apaga solo.
# (Pensado para usarlo en una sola laptop. Si varias personas lo usan a la vez, ponlo en False.)
APAGAR_AL_CERRAR_SESION = True
# =========================================================================


def hash_pw(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000).hex()
    return f"{salt}${digest}"


def verify_pw(password: str, stored: str) -> bool:
    try:
        salt, digest = stored.split("$", 1)
    except ValueError:
        return False
    return hmac.compare_digest(hash_pw(password, salt), stored)


def hacer_respaldo():
    """Copia segura de la base de datos (una por día, se actualiza cada 2 horas)."""
    try:
        hoy = datetime.now(timezone(timedelta(hours=-5))).strftime("%Y-%m-%d")
        carpeta = os.path.join(BASE_DIR, "respaldos")
        os.makedirs(carpeta, exist_ok=True)
        destino = os.path.join(carpeta, f"auto_{hoy}.db")
        src, dst = sqlite3.connect(DB_PATH), sqlite3.connect(destino)
        with dst:
            src.backup(dst)
        src.close()
        dst.close()
        autos = sorted(f for f in os.listdir(carpeta) if f.startswith("auto_") and f.endswith(".db"))
        for viejo in autos[:-DIAS_A_CONSERVAR]:
            os.remove(os.path.join(carpeta, viejo))
        if CARPETA_RESPALDO_EXTRA and os.path.isdir(CARPETA_RESPALDO_EXTRA):
            shutil.copy2(destino, os.path.join(CARPETA_RESPALDO_EXTRA, os.path.basename(destino)))
    except Exception as e:
        print("Aviso: no se pudo hacer el respaldo:", repr(e))


HTTPD = None


def apagar_servidor():
    """Guarda un respaldo y apaga el servidor de forma limpia."""
    time.sleep(0.8)  # deja que el navegador reciba la respuesta
    hacer_respaldo()
    if HTTPD is not None:
        HTTPD.shutdown()


def puerto_ocupado(port):
    with socket.socket() as sk:
        sk.settimeout(0.5)
        return sk.connect_ex(("127.0.0.1", port)) == 0


def respaldo_periodico():
    while True:
        hacer_respaldo()
        time.sleep(2 * 3600)


def to_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def to_float(value, default=0.0):
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def fmt_money(v):
    return f"{float(v or 0):.2f}".replace(".", ",")


def safe_cell(v):
    """Evita inyección de fórmulas al abrir el CSV en Excel."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('admin', 'operador')),
                created_at TEXT DEFAULT (datetime('now','-5 hours'))
            );

            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT UNIQUE NOT NULL,
                category TEXT NOT NULL DEFAULT 'Producto Terminado',
                name TEXT NOT NULL,
                measure TEXT DEFAULT '',
                color TEXT DEFAULT '',
                unit TEXT NOT NULL DEFAULT 'paquetes',
                stock INTEGER NOT NULL DEFAULT 0,
                min_stock INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT DEFAULT (datetime('now','-5 hours'))
            );

            CREATE TABLE IF NOT EXISTS movements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                kind TEXT NOT NULL CHECK(kind IN ('ENTRADA', 'SALIDA')),
                qty INTEGER NOT NULL CHECK(qty > 0),
                reason TEXT NOT NULL,
                note TEXT DEFAULT '',
                actor TEXT NOT NULL,
                unit_price REAL NOT NULL DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now','-5 hours'))
            );
            """
        )
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(products)").fetchall()]
        if "category" not in cols:
            conn.execute("ALTER TABLE products ADD COLUMN category TEXT NOT NULL DEFAULT 'Producto Terminado'")
        mcols = [r["name"] for r in conn.execute("PRAGMA table_info(movements)").fetchall()]
        if "unit_price" not in mcols:
            conn.execute("ALTER TABLE movements ADD COLUMN unit_price REAL NOT NULL DEFAULT 0")
        for col, ddl in (("voided", "INTEGER NOT NULL DEFAULT 0"), ("voided_by", "TEXT DEFAULT ''"), ("voided_at", "TEXT DEFAULT ''")):
            if col not in mcols:
                conn.execute(f"ALTER TABLE movements ADD COLUMN {col} {ddl}")
        ucols = [r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        if "active" not in ucols:
            conn.execute("ALTER TABLE users ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bobinas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                measure TEXT NOT NULL,
                weight REAL NOT NULL,
                note TEXT DEFAULT '',
                actor TEXT NOT NULL,
                voided INTEGER NOT NULL DEFAULT 0,
                voided_by TEXT DEFAULT '',
                voided_at TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now','-5 hours'))
            )
            """
        )
        bcols = [r["name"] for r in conn.execute("PRAGMA table_info(bobinas)").fetchall()]
        for col, ddl in (("status", "TEXT NOT NULL DEFAULT 'pendiente'"), ("checked_by", "TEXT DEFAULT ''"), ("checked_at", "TEXT DEFAULT ''"), ("product_id", "INTEGER")):
            if col not in bcols:
                conn.execute(f"ALTER TABLE bobinas ADD COLUMN {col} {ddl}")


def get_current_user(environ):
    cookie_header = environ.get("HTTP_COOKIE", "")
    if not cookie_header:
        return None
    cookie = SimpleCookie()
    try:
        cookie.load(cookie_header)
    except Exception:
        return None
    morsel = cookie.get("fabrica_session")
    if not morsel:
        return None
    session = SESSIONS.get(morsel.value)
    if not session:
        return None
    with get_db() as conn:
        user = conn.execute(
            "SELECT id, username, role, active FROM users WHERE id = ?", (session["user_id"],)
        ).fetchone()
        return dict(user) if user and user["active"] else None


def json_response(start_response, payload, status="200 OK", extra_headers=None):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = [
        ("Content-Type", "application/json; charset=utf-8"),
        ("Content-Length", str(len(body))),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    start_response(status, headers)
    return [body]


def html_response(start_response, html_text, status="200 OK"):
    body = html_text.encode("utf-8")
    headers = [
        ("Content-Type", "text/html; charset=utf-8"),
        ("Content-Length", str(len(body))),
    ]
    start_response(status, headers)
    return [body]


def csv_response(start_response, filename: str, headers_row: list[str], rows: list[list]):
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    writer.writerow(headers_row)
    for r in rows:
        writer.writerow([safe_cell(c) for c in r])
    body = ("\ufeff" + buf.getvalue()).encode("utf-8")
    headers = [
        ("Content-Type", "text/csv; charset=utf-8"),
        ("Content-Disposition", f'attachment; filename="{filename}"'),
        ("Content-Length", str(len(body))),
    ]
    start_response("200 OK", headers)
    return [body]


def read_json(environ):
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
        raw = environ["wsgi.input"].read(length) if length > 0 else b"{}"
        data = json.loads(raw.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


HTML_PAGE = """<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Fábrica Demo — Control de Producción e Inventario</title>
  <style>
    :root {
      --navy: #14225c;
      --navy-mid: #1f358a;
      --sky: #0284c7;
      --sky-bright: #0ea5e9;
      --bg: #eef4fa;
      --surface: #ffffff;
      --surface-soft: #f7faff;
      --line: #cbdcf0;
      --line-strong: #94b5db;
      --ink: #0f1c4d;
      --muted: #526887;
      --green: #15803d;
      --green-bg: #dcfce7;
      --red: #be123c;
      --red-bg: #ffe4e6;
      --amber: #b45309;
      --amber-bg: #fef3c7;
      --shadow-sm: 0 2px 8px rgba(20, 34, 92, 0.06);
      --shadow-md: 0 10px 26px rgba(20, 34, 92, 0.10);
    }

    * { box-sizing: border-box; font-family: "Segoe UI", system-ui, -apple-system, Roboto, sans-serif; }

    body {
      margin: 0;
      background:
        radial-gradient(circle at 12% 0%, rgba(14, 165, 233, 0.14), transparent 36%),
        radial-gradient(circle at 90% 8%, rgba(31, 53, 138, 0.11), transparent 34%),
        var(--bg);
      color: var(--ink);
      min-height: 100vh;
    }

    .container { max-width: 1480px; margin: 18px auto 28px; padding: 0 14px; }

    .card {
      background: var(--surface);
      border: 1px solid var(--line);
      border-radius: 12px;
      padding: 16px 18px;
      margin-bottom: 14px;
      box-shadow: var(--shadow-sm);
    }

    .header-banner {
      background: linear-gradient(125deg, #0c163d 0%, var(--navy) 48%, var(--sky) 100%);
      color: #fff;
      border: 1px solid rgba(255, 255, 255, 0.16);
      border-radius: 14px;
      padding: 16px 20px;
      box-shadow: var(--shadow-md);
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 14px;
    }

    .brand-corner { display: flex; align-items: center; gap: 14px; }
    .logo-box {
      background: #fff;
      border: 2px solid rgba(255, 255, 255, 0.85);
      border-radius: 12px;
      padding: 5px 11px;
      display: flex;
      align-items: center;
      justify-content: center;
      box-shadow: 0 4px 12px rgba(0, 0, 0, 0.16);
    }

    .title-wrap h1 { margin: 0; font-size: 19px; font-weight: 800; letter-spacing: -0.2px; color: #fff; }
    .title-wrap .sub { font-size: 12.5px; color: #e0f2fe; margin-top: 3px; display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }

    h2, h3 { margin: 0 0 10px 0; font-size: 15px; font-weight: 800; color: var(--navy); letter-spacing: -0.1px; }
    .muted { color: var(--muted); font-size: 12px; }
    .error { color: #b91c1c; font-size: 13px; margin-top: 6px; min-height: 18px; font-weight: 700; }

    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(148px, 1fr)); gap: 10px; }

    .stats {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
      gap: 10px;
      margin-bottom: 14px;
    }

    .stat {
      background: linear-gradient(180deg, #ffffff 0%, var(--surface-soft) 100%);
      border: 1px solid var(--line);
      border-top: 4px solid var(--sky);
      border-radius: 10px;
      padding: 11px 14px;
      box-shadow: var(--shadow-sm);
    }
    .stat.prod-stat { border-top-color: #0284c7; }
    .stat.sale-stat { border-top-color: #e11d48; }
    .stat.in-stat { border-top-color: #16a34a; }
    .stat.out-stat { border-top-color: #d97706; }
    .stat .label-top { font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.4px; color: var(--muted); }
    .stat .num { font-size: 22px; font-weight: 900; color: var(--navy); margin-top: 3px; font-variant-numeric: tabular-nums; }

    label {
      display: block;
      font-size: 11px;
      font-weight: 800;
      color: var(--navy);
      margin-bottom: 4px;
      text-transform: uppercase;
      letter-spacing: 0.35px;
    }

    input, select {
      width: 100%;
      padding: 7px 9px;
      border: 1px solid var(--line-strong);
      border-radius: 7px;
      font-size: 13px;
      background: #fff;
      color: var(--ink);
      transition: border-color 0.15s ease, box-shadow 0.15s ease, background 0.15s ease;
    }

    input:focus, select:focus {
      outline: none;
      border-color: var(--sky);
      background: #f8fcff;
      box-shadow: 0 0 0 3px rgba(2, 132, 199, 0.14);
    }

    .num-in { text-align: right; font-variant-numeric: tabular-nums; }

    button {
      padding: 7px 13px;
      border: none;
      border-radius: 7px;
      font-size: 12.5px;
      font-weight: 700;
      cursor: pointer;
      background: var(--sky);
      color: #fff;
      transition: transform 0.06s ease, background 0.15s ease, box-shadow 0.15s ease;
      box-shadow: 0 2px 5px rgba(20, 34, 92, 0.08);
    }
    button:hover { background: #0369a1; box-shadow: 0 4px 10px rgba(20, 34, 92, 0.14); }
    button:active { transform: translateY(1px) scale(0.98); }

    button.navy { background: var(--navy); }
    button.navy:hover { background: #0c163d; }
    button.ok { background: var(--green); }
    button.ok:hover { background: #166534; }
    button.warn { background: var(--amber); }
    button.warn:hover { background: #92400e; }
    button.danger { background: var(--red); }
    button.danger:hover { background: #9f1239; }

    button.ghost-light {
      background: rgba(255, 255, 255, 0.14);
      border: 1px solid rgba(255, 255, 255, 0.34);
      color: #fff;
      box-shadow: none;
    }
    button.ghost-light:hover { background: rgba(255, 255, 255, 0.24); }

    .tabs { display: flex; flex-wrap: wrap; gap: 7px; margin-bottom: 14px; }
    .tab-btn {
      background: #fff;
      color: var(--navy);
      border: 1px solid var(--line);
      padding: 9px 15px;
      border-radius: 9px;
      font-size: 13px;
      font-weight: 700;
      box-shadow: var(--shadow-sm);
    }
    .tab-btn:hover { background: #f0f7ff; border-color: var(--line-strong); }
    .tab-btn.active {
      background: linear-gradient(135deg, var(--navy) 0%, var(--navy-mid) 100%);
      color: #fff;
      border-color: var(--navy);
      box-shadow: 0 4px 12px rgba(20, 34, 92, 0.22);
    }

    .sheet-toolbar {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      margin-bottom: 12px;
    }
    .toolbar-filters { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }

    .new-panel {
      background: linear-gradient(180deg, #f3f9ff 0%, #eaf4fd 100%);
      border: 1px solid var(--line-strong);
      border-radius: 10px;
      padding: 12px 14px;
      margin-bottom: 14px;
    }

    .sheet-wrap {
      overflow-x: auto;
      border: 1px solid var(--line);
      border-radius: 9px;
      background: #fff;
    }

    table.sheet {
      width: 100%;
      border-collapse: collapse;
      font-size: 13px;
      font-variant-numeric: tabular-nums;
    }
    table.sheet th, table.sheet td {
      border: 1px solid #dbe8f5;
      padding: 6px 8px;
      vertical-align: middle;
    }
    table.sheet thead th {
      background: linear-gradient(180deg, #e4f0fc 0%, #d4e7fa 100%);
      color: var(--navy);
      font-size: 11px;
      font-weight: 800;
      text-transform: uppercase;
      letter-spacing: 0.4px;
      white-space: nowrap;
      position: sticky;
      top: 0;
      z-index: 2;
    }
    table.sheet tbody tr:nth-child(even) td { background: #fbfdff; }
    table.sheet tbody tr:hover td { background: #edf6ff; }
    table.sheet tfoot td {
      background: linear-gradient(180deg, #eaf3fc 0%, #dcebfa 100%);
      font-weight: 900;
      color: var(--navy);
      border-top: 2px solid var(--navy);
      padding: 8px;
    }

    .cell-input {
      padding: 5px 7px !important;
      font-size: 12.5px !important;
      border-radius: 5px !important;
      border: 1px solid transparent !important;
      background: transparent !important;
      box-shadow: none !important;
    }
    .cell-input:hover, .cell-input:focus {
      border-color: var(--sky) !important;
      background: #fff !important;
      box-shadow: 0 0 0 2px rgba(2, 132, 199, 0.14) !important;
    }

    .measure-pill {
      display: inline-block;
      background: #e0f2fe;
      color: var(--navy);
      border: 1px solid #bae6fd;
      border-radius: 6px;
      padding: 2px 7px;
      font-weight: 800;
      font-size: 12px;
    }

    .cell-num { width: 66px; text-align: right; }
    .right { text-align: right; }
    .center { text-align: center; }

    .badge {
      display: inline-block;
      padding: 3px 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 800;
      background: #e0f2fe;
      color: var(--navy);
      white-space: nowrap;
    }
    .badge.in { background: var(--green-bg); color: var(--green); }
    .badge.out { background: var(--red-bg); color: var(--red); }
    .badge.low { background: var(--amber-bg); color: var(--amber); }

    .row-actions { display: flex; gap: 4px; flex-wrap: nowrap; align-items: center; }
    .mini-btn { padding: 5px 9px; font-size: 11.5px; white-space: nowrap; }
    .step-btn { padding: 4px 8px; font-size: 11.5px; border-radius: 6px; }

    .auth-box { max-width: 430px; margin: 54px auto; padding: 22px 24px; border-radius: 14px; }
    .auth-logo { display: flex; justify-content: center; margin-bottom: 14px; }

    .toast {
      position: fixed;
      bottom: 20px;
      right: 20px;
      background: var(--green);
      color: #fff;
      padding: 10px 16px;
      border-radius: 9px;
      font-size: 13px;
      font-weight: 800;
      box-shadow: 0 10px 24px rgba(15, 28, 77, 0.24);
      opacity: 0;
      pointer-events: none;
      transform: translateY(10px);
      transition: opacity 0.2s ease, transform 0.2s ease;
      z-index: 999;
    }
    .toast.show { opacity: 1; transform: translateY(0); }
    .toast.err { background: var(--red); }
    body { font-size: 15px; }
    button { font-size: 14px; padding: 9px 15px; }
    input, select { font-size: 15px; padding: 9px 10px; }
    .step-btn { padding: 10px 14px; font-size: 14px; border-radius: 8px; }
    .tab-btn { font-size: 15px; padding: 11px 18px; }
    table.sheet { font-size: 14px; }

    /* ===== Diseño renovado ===== */
    :root { --bg: #f1f5f9; --line: #dbe4ee; --radius: 14px; }
    body { background: var(--bg); }
    .container { max-width: 1400px; }
    .card { border-radius: var(--radius); border: 1px solid var(--line); box-shadow: 0 1px 3px rgba(15, 28, 77, 0.06); padding: 20px 22px; }
    .header-banner { background: linear-gradient(120deg, #14225c 0%, #1f358a 60%, #0284c7 100%); border-radius: 16px; padding: 16px 22px; }
    .stat { border-radius: var(--radius); border: 1px solid var(--line); border-top-width: 5px; box-shadow: 0 1px 3px rgba(15, 28, 77, 0.06); background: #fff; padding: 14px 16px; transition: transform 0.12s ease, box-shadow 0.12s ease; }
    .measure-card:hover { transform: translateY(-2px); box-shadow: 0 8px 20px rgba(15, 28, 77, 0.12); }
    .stat .num { font-size: 26px; }
    .stat .label-top { font-size: 11.5px; }
    .tabs { gap: 8px; }
    .tab-btn { border-radius: 999px; background: #fff; box-shadow: none; border: 1px solid var(--line); }
    .tab-btn.active { background: var(--navy); border-color: var(--navy); box-shadow: 0 3px 10px rgba(20, 34, 92, 0.25); }
    .sheet-wrap { border-radius: 12px; border: 1px solid var(--line); }
    table.sheet th, table.sheet td { border: none; border-bottom: 1px solid #e6edf5; padding: 9px 10px; }
    table.sheet thead th { background: #eaf1f9; border-bottom: 2px solid #c9d8ea; }
    table.sheet tbody tr:nth-child(even) td { background: #fff; }
    table.sheet tbody tr:hover td { background: #f0f7ff; }
    .group-row { background: #e0efff; color: var(--navy); font-weight: 900; font-size: 15.5px; padding: 11px 12px !important; border-left: 5px solid var(--sky) !important; }
    .row-low td { background: #fff1f2 !important; }
    .badge { padding: 4px 10px; font-size: 12px; }
    .badge.low { background: #fee2e2; color: #b91c1c; }
    .step-btn { min-width: 84px; }
    button { border-radius: 9px; }
    .toast { border-radius: 12px; font-size: 15px; padding: 13px 20px; }

    @media (max-width: 768px) {
      .container { padding: 0 8px; margin-top: 8px; }
      .header-banner { padding: 12px; }
      .title-wrap h1 { font-size: 16px; }
      .stats { grid-template-columns: repeat(2, 1fr); }
      .stat .num { font-size: 22px; }
      .grid { grid-template-columns: 1fr 1fr; }
      .tabs { flex-wrap: nowrap; overflow-x: auto; padding-bottom: 4px; }
      .tab-btn { white-space: nowrap; }
      .card { padding: 14px 12px; }
      input, select, button { min-height: 44px; }
      .row-actions { flex-wrap: wrap; }
      .toolbar-filters { width: 100%; }
      .toolbar-filters select, .toolbar-filters input { width: 100% !important; }
      .toast { left: 12px; right: 12px; bottom: 12px; text-align: center; }
    }

    @media print {
      body { background: #fff; }
      .container { margin: 0; max-width: none; padding: 0; }
      .header-banner .row-actions, .tabs, .toolbar-filters, .sheet-toolbar .row-actions, .new-panel, .no-print, .toast { display: none !important; }
      .card, .stat { box-shadow: none; }
      .sheet-wrap { overflow: visible; }
      table.sheet thead th { position: static; }
      .measure-card { break-inside: avoid; }
    }

    /* ===== Portada ===== */
    .cover { display: grid; grid-template-columns: 1.1fr 1fr; max-width: 980px; margin: 48px auto; border-radius: 22px; overflow: hidden; background: #fff; box-shadow: 0 24px 60px rgba(20, 34, 92, 0.20); }
    .cover-brand { position: relative; color: #fff; padding: 44px 38px; display: flex; flex-direction: column; justify-content: center; gap: 22px;
      background: radial-gradient(circle at 85% 12%, rgba(255,255,255,0.16), transparent 34%), radial-gradient(circle at 10% 95%, rgba(14,165,233,0.45), transparent 40%), linear-gradient(135deg, #0c163d 0%, #14225c 50%, #0284c7 100%); }
    .cover-brand .logo-box { align-self: flex-start; }
    .cover-brand h1 { margin: 0; font-size: 30px; line-height: 1.15; font-weight: 900; letter-spacing: -0.4px; }
    .cover-brand p { margin: 6px 0 0; color: #bae6fd; font-size: 16px; font-weight: 600; }
    .cover-points { list-style: none; padding: 0; margin: 4px 0 0; display: grid; gap: 12px; }
    .cover-points li { display: flex; gap: 12px; align-items: center; font-weight: 600; font-size: 15px; }
    .cover-points span { background: rgba(255,255,255,0.18); border-radius: 10px; width: 34px; height: 34px; display: grid; place-items: center; font-size: 17px; }
    .cover-form { border: none; border-radius: 0; box-shadow: none; margin: 0; padding: 48px 42px; display: flex; flex-direction: column; justify-content: center; }
    @media (max-width: 768px) {
      .cover { grid-template-columns: 1fr; margin: 10px auto; }
      .cover-brand { padding: 26px 22px; gap: 16px; }
      .cover-brand h1 { font-size: 22px; }
      .cover-points { display: none; }
      .cover-form { padding: 26px 22px; }
    }

    /* ===== Panel con barra lateral ===== */
    #app.container { max-width: none; margin: 0; padding: 0; }
    .shell { display: flex; min-height: 100vh; }
    .sidebar { width: 240px; flex-shrink: 0; background: #2c3b41; color: #cbd5e1; padding: 16px 12px; display: flex; flex-direction: column; gap: 4px; position: sticky; top: 0; height: 100vh; overflow-y: auto; }
    .side-logo { display: flex; justify-content: center; margin-bottom: 12px; }
    .side-title { font-size: 11px; font-weight: 800; letter-spacing: 1px; color: #7f93a0; margin: 14px 8px 4px; }
    .nav-btn { display: block; width: 100%; text-align: left; background: transparent; color: #cbd5e1; box-shadow: none; border-radius: 8px; padding: 11px 14px; font-size: 14.5px; font-weight: 600; text-decoration: none; }
    .nav-btn:hover { background: rgba(255,255,255,0.09); color: #fff; box-shadow: none; }
    .nav-btn.active { background: #29b6f6; color: #fff; }
    .main { flex: 1; min-width: 0; }
    .topbar { background: #fff; border-bottom: 1px solid var(--line); padding: 14px 24px; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; font-size: 14px; }
    .content { padding: 22px 24px; max-width: 1400px; }
    .page-title { font-size: 20px; margin-bottom: 14px; }
    .tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 14px; margin-bottom: 18px; }
    .tile { border-radius: 8px; color: #fff; padding: 16px 20px; display: flex; justify-content: space-between; align-items: center; min-height: 100px; box-shadow: 0 2px 6px rgba(15, 28, 77, 0.15); }
    .tile-num { font-size: 28px; font-weight: 900; font-variant-numeric: tabular-nums; }
    .tile-label { font-size: 11.5px; font-weight: 700; letter-spacing: 0.4px; opacity: 0.95; margin-top: 2px; }
    .tile-ico { font-size: 42px; opacity: 0.4; }
    .chart { display: flex; gap: 6px; align-items: flex-end; padding-top: 6px; overflow-x: auto; }
    .bar-col { flex: 1; min-width: 38px; display: flex; flex-direction: column; align-items: center; }
    .bar-val { font-size: 10px; color: var(--muted); height: 14px; white-space: nowrap; }
    .bar-track { height: 170px; width: 100%; display: flex; align-items: flex-end; justify-content: center; border-bottom: 2px solid #cbd5e1; }
    .bar { width: 62%; background: linear-gradient(180deg, #29b6f6, #0284c7); border-radius: 6px 6px 0 0; }
    .bar-lab { font-size: 11px; color: var(--muted); margin-top: 4px; }
    @media (max-width: 768px) {
      .shell { flex-direction: column; }
      .sidebar { width: auto; height: auto; position: static; flex-direction: row; overflow-x: auto; padding: 8px; gap: 6px; }
      .side-logo, .side-title { display: none; }
      .nav-btn { white-space: nowrap; width: auto; }
      .content { padding: 14px 10px; }
      .topbar { padding: 10px 12px; }
    }
    @media print { .sidebar, .topbar { display: none !important; } .shell { display: block; } .content { padding: 0; } }
    .bob-grid th, .bob-grid td { border: 1px solid #dbe4ee; }
    .bob-grid td { min-width: 110px; height: 32px; padding: 4px 10px; }
    .bob-grid th { min-width: 110px; }

    /* ===== Bobinas separadas por medida ===== */
    .bob-block { margin-bottom: 18px; }
    .bob-title { background: #e0efff; color: var(--navy); font-weight: 900; font-size: 14px; padding: 8px 12px; border-left: 5px solid var(--sky); border-radius: 6px 6px 0 0; }
    table.sheet.bob-grid thead th { background: #8fc74a; color: #fff; border: 1px solid #7ab038; }
    table.sheet.bob-grid tbody tr td.bob-n { background: #8fc74a; color: #fff; font-weight: 800; min-width: 44px; width: 44px; text-align: center; }
    @media print { .bob-block { break-inside: avoid; } }
  </style>
</head>
<body>
  <div id="app" class="container"></div>
  <div id="toast" class="toast"></div>
  <script>
    const $ = (id) => document.getElementById(id);
    const MOTIVOS_IN = __MOTIVOS_IN__;
    const MOTIVOS_OUT = __MOTIVOS_OUT__;
    const UNIDADES = __UNIDADES__;
    const CATEGORIAS = __CATEGORIAS__;
    const USE_FILE = __USE_FILE__;
    const SHUTDOWN = __APAGAR__;
    let ME = null;
    let DATA = { products: [], movements: [], all_movements: [], users: [] };
    let ACTIVE_TAB = "home";
    let SHOW_NEW_FORM = false;
    let FILTER_TEXT = "";
    let FILTER_CAT = "ALL";
    let FILTER_MEASURE = "ALL";
    let BOB_PERIOD = "all";
    let BOB_STATUS = "all";
    let MOV_FILTER_KIND = "ALL";
    let MOV_FILTER_TEXT = "";
    let toastTimer = null;

    const money = (n) => Number(n || 0).toLocaleString("es-PE", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

    const mkey = (p) => String(p.measure || "").trim().toLowerCase() || "sin medida";
    const mlabel = (p) => String(p.measure || "").trim() || "Sin medida";

    const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
    ));

    function notify(msg, isErr = false) {
      const el = $("toast");
      el.textContent = msg;
      el.className = "toast show" + (isErr ? " err" : "");
      clearTimeout(toastTimer);
      toastTimer = setTimeout(() => { el.className = "toast"; }, 2200);
    }

    function brandLogoHtml(size = "md") {
      if (USE_FILE) {
        const h = size === "lg" ? 96 : 54;
        return `<div class="logo-box"><img src="/logo.png?v=2" alt="Fábrica Demo" style="height:${h}px;width:auto;display:block" /></div>`;
      }
      const w = size === "lg" ? 195 : 150;
      const h = size === "lg" ? 58 : 42;
      return `
        <div class="logo-box" title="Fábrica Demo">
          <svg width="${w}" height="${h}" viewBox="0 0 220 68" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Fábrica Demo">
            <rect x="8" y="8" width="204" height="52" rx="14" fill="#0f766e"/>
            <text x="110" y="42" text-anchor="middle" fill="#ffffff" font-family="Arial, sans-serif" font-weight="700" font-size="23">Fábrica Demo</text>
          </svg>
        </div>
      `;
    }

    async function api(url, opts = {}) {
      const res = await fetch(url, {
        method: opts.method || "GET",
        headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
        body: opts.body ? JSON.stringify(opts.body) : undefined,
      });
      const data = await res.json().catch(() => ({}));
      if (res.status === 401 && !url.includes("/api/login") && !url.includes("/api/setup")) { location.reload(); return {}; }
      if (!res.ok) throw new Error(data.error || "Error en la solicitud");
      return data;
    }

    async function loadSession() {
      const meRes = await api("/api/me");
      ME = meRes.user;
      if (!ME) {
        renderAuth(meRes.needs_setup);
        return;
      }
      await loadDashboard();
    }

    function renderAuth(needsSetup) {
      $("app").innerHTML = `
        <div class="cover">
          <div class="cover-brand">
            ${brandLogoHtml("lg")}
            <div>
              <h1>Control de Producción e Inventario</h1>
              <p>Fábrica Demo</p>
            </div>
            <ul class="cover-points">
              <li><span>📦</span> Stock por medida, siempre al día</li>
              <li><span>💰</span> Ventas y montos vendidos</li>
              <li><span>📋</span> Historial de cada movimiento</li>
            </ul>
          </div>
          <div class="card cover-form">
            <h2 style="font-size:22px;margin-bottom:4px">${needsSetup ? "Crear administrador" : "Bienvenido 👋"}</h2>
            <p class="muted" style="font-size:14px;margin:0 0 18px">${needsSetup ? "Crea la cuenta principal para gestionar la planilla de fábrica." : "Ingresa tu usuario y contraseña para continuar."}</p>
            <div style="margin-bottom:12px"><label>Usuario</label><input id="u" placeholder="Tu usuario" autocomplete="username" /></div>
            <div style="margin-bottom:16px"><label>Contraseña (mín. 8 caracteres)</label><input id="p" type="password" placeholder="••••••••" autocomplete="current-password" /></div>
            <button id="go" class="navy" style="width:100%;padding:12px 14px;font-size:16px">${needsSetup ? "Crear y entrar" : "Entrar al sistema"}</button>
            <div id="err" class="error"></div>
            <div class="muted" style="margin-top:auto;padding-top:18px;text-align:center">© Fábrica Demo</div>
          </div>
        </div>
      `;
      ["u", "p"].forEach(id => { $(id).onkeydown = (e) => { if (e.key === "Enter") $("go").click(); }; });
      $("u").focus();
      $("go").onclick = async () => {
        $("err").textContent = "";
        try {
          await api(needsSetup ? "/api/setup" : "/api/login", {
            method: "POST",
            body: { username: $("u").value.trim(), password: $("p").value },
          });
          await loadSession();
        } catch (e) { $("err").textContent = e.message; }
      };
    }

    async function loadDashboard() {
      DATA = await api("/api/dashboard");
      renderDashboard();
    }

    function reasonOptions(kind) {
      const list = kind === "SALIDA" ? MOTIVOS_OUT : MOTIVOS_IN;
      return list.map(m => `<option value="${esc(m)}">${esc(m)}</option>`).join("");
    }

    async function quickMovement(id, kind, qty, noteText = "Movimiento rápido", customReason = null, price = 0) {
      if (!qty || qty <= 0) {
        notify("Ingresa una cantidad mayor a 0", true);
        return;
      }
      const reason = customReason || (kind === "ENTRADA"
        ? (MOTIVOS_IN[0] || "Avance de Producción")
        : (MOTIVOS_OUT[0] || "Venta / Despacho"));
      try {
        const prod = DATA.products.find(p => p.id === id);
        const nuevo = prod ? prod.stock + (kind === "ENTRADA" ? qty : -qty) : "";
        await api("/api/movements", {
          method: "POST",
          body: { product_id: id, kind, qty, reason, note: noteText, unit_price: price },
        });
        const total = kind === "SALIDA" && price > 0 ? ` · S/ ${money(qty * price)}` : "";
        notify(`${kind === "ENTRADA" ? "+" : "-"}${qty} → Stock: ${nuevo}${total}`);
        await loadDashboard();
      } catch (e) {
        notify(e.message, true);
      }
    }

    async function autoSaveRow(id) {
      try {
        await api("/api/products", {
          method: "PUT",
          body: {
            id,
            code: document.querySelector(`.row-code[data-id="${id}"]`).value.trim(),
            category: document.querySelector(`.row-cat[data-id="${id}"]`)?.value,
            name: document.querySelector(`.row-name[data-id="${id}"]`).value.trim(),
            measure: document.querySelector(`.row-measure[data-id="${id}"]`).value.trim(),
            color: document.querySelector(`.row-color[data-id="${id}"]`).value.trim(),
            unit: document.querySelector(`.row-unit[data-id="${id}"]`).value.trim() || "paquetes",
            min_stock: Number(document.querySelector(`.row-min[data-id="${id}"]`).value || 0),
          },
        });
        notify("✓ Celda guardada");
        await loadDashboard();
      } catch (e) {
        notify(e.message, true);
      }
    }

    function renderDashboard() {
      const isAdmin = ME.role === "admin";
      const hora = new Date().getHours();
      const saludo = hora < 12 ? "Buenos días" : hora < 19 ? "Buenas tardes" : "Buenas noches";
      const hoy = new Date().toLocaleDateString("es-PE", { weekday: "long", day: "numeric", month: "long" });
      const allMovsRaw = DATA.all_movements || DATA.movements || [];
      const allMovs = allMovsRaw.filter(m => !m.voided);

      const q = FILTER_TEXT.trim().toLowerCase();
      const filteredProducts = DATA.products.filter(p => {
        const catOk = FILTER_CAT === "ALL" || (p.category || "Producto Terminado") === FILTER_CAT;
        const textOk = !q || [p.code, p.category, p.name, p.measure, p.color, p.unit]
          .some(v => String(v || "").toLowerCase().includes(q));
        const measOk = FILTER_MEASURE === "ALL" || mkey(p) === FILTER_MEASURE;
        return catOk && textOk && measOk;
      });

      const sortedProducts = [...filteredProducts].sort((a, b) =>
        mkey(a).localeCompare(mkey(b), "es", { numeric: true }) || String(a.code).localeCompare(String(b.code), "es", { numeric: true }));

      const mq = MOV_FILTER_TEXT.trim().toLowerCase();
      const filteredMovs = allMovsRaw.filter(m => {
        const kindOk = MOV_FILTER_KIND === "ALL" || m.kind === MOV_FILTER_KIND;
        const textOk = !mq || [m.code, m.name, m.reason, m.note, m.actor, m.created_at]
          .some(v => String(v || "").toLowerCase().includes(mq));
        return kindOk && textOk;
      });

      const perProduct = {};
      DATA.products.forEach(p => {
        perProduct[p.id] = { avance: 0, vendido: 0, monto: 0 };
      });
      allMovs.forEach(m => {
        if (!perProduct[m.product_id]) return;
        const r = String(m.reason || "").toLowerCase();
        if (m.kind === "ENTRADA" && (r.includes("avance") || r.includes("producción") || r.includes("produccion"))) {
          perProduct[m.product_id].avance += Number(m.qty || 0);
        }
        if (m.kind === "SALIDA" && (r.includes("venta") || r.includes("despacho"))) {
          perProduct[m.product_id].vendido += Number(m.qty || 0);
          perProduct[m.product_id].monto += Number(m.qty || 0) * Number(m.unit_price || 0);
        }
      });

      const groups = {};
      DATA.products.forEach(p => {
        const k = mkey(p);
        if (!groups[k]) groups[k] = { label: mlabel(p), units: {}, monto: 0, low: false };
        groups[k].units[p.unit] = (groups[k].units[p.unit] || 0) + Number(p.stock || 0);
        groups[k].monto += Number(perProduct[p.id]?.monto || 0);
        if (Number(p.min_stock) > 0 && Number(p.stock) <= Number(p.min_stock)) groups[k].low = true;
      });
      const measureKeys = Object.keys(groups).sort((a, b) => a.localeCompare(b, "es", { numeric: true }));

      const totalStockAll = DATA.products.reduce((acc, p) => acc + Number(p.stock || 0), 0);
      const totalStockFiltered = filteredProducts.reduce((acc, p) => acc + Number(p.stock || 0), 0);
      const totalAvanceFiltered = filteredProducts.reduce((acc, p) => acc + Number(perProduct[p.id]?.avance || 0), 0);
      const totalVendidoFiltered = filteredProducts.reduce((acc, p) => acc + Number(perProduct[p.id]?.vendido || 0), 0);

      const totalAvanceAll = allMovs
        .filter(m => m.kind === "ENTRADA" && ["avance", "producción", "produccion"].some(w => String(m.reason || "").toLowerCase().includes(w)))
        .reduce((acc, m) => acc + Number(m.qty || 0), 0);
      const totalVendidoAll = allMovs
        .filter(m => m.kind === "SALIDA" && ["venta", "despacho"].some(w => String(m.reason || "").toLowerCase().includes(w)))
        .reduce((acc, m) => acc + Number(m.qty || 0), 0);
      const totalMontoAll = allMovs
        .filter(m => m.kind === "SALIDA" && ["venta", "despacho"].some(w => String(m.reason || "").toLowerCase().includes(w)))
        .reduce((acc, m) => acc + Number(m.qty || 0) * Number(m.unit_price || 0), 0);
      const totalMontoFiltered = filteredProducts.reduce((acc, p) => acc + Number(perProduct[p.id]?.monto || 0), 0);
      const totalEntradasAll = allMovs.filter(m => m.kind === "ENTRADA").reduce((acc, m) => acc + Number(m.qty || 0), 0);
      const totalSalidasAll = allMovs.filter(m => m.kind === "SALIDA").reduce((acc, m) => acc + Number(m.qty || 0), 0);

      const pad = (n) => String(n).padStart(2, "0");
      const ymd = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
      const todayStr = ymd(new Date());
      const monthStr = todayStr.slice(0, 7);
      const isSale = (m) => m.kind === "SALIDA" && ["venta", "despacho"].some(w => String(m.reason || "").toLowerCase().includes(w));
      const amount = (m) => Number(m.qty || 0) * Number(m.unit_price || 0);
      const salesToday = allMovs.filter(m => isSale(m) && String(m.created_at || "").startsWith(todayStr));
      const ventasHoy = salesToday.reduce((a, m) => a + amount(m), 0);
      const ventasMes = allMovs.filter(m => isSale(m) && String(m.created_at || "").startsWith(monthStr)).reduce((a, m) => a + amount(m), 0);
      const movsHoy = allMovs.filter(m => String(m.created_at || "").startsWith(todayStr)).length;
      const lowCount = DATA.products.filter(p => Number(p.min_stock) > 0 && Number(p.stock) <= Number(p.min_stock)).length;
      const chartDays = [];
      for (let i = 13; i >= 0; i--) {
        const d = new Date(); d.setDate(d.getDate() - i);
        const key = ymd(d);
        chartDays.push({ label: `${pad(d.getDate())}/${pad(d.getMonth() + 1)}`, total: allMovs.filter(m => isSale(m) && String(m.created_at || "").startsWith(key)).reduce((a, m) => a + amount(m), 0) });
      }
      const chartMax = Math.max(...chartDays.map(d => d.total), 0);
      const tile = (bg, num, label, ico) => `<div class="tile" style="background:${bg}"><div><div class="tile-num">${num}</div><div class="tile-label">${label}</div></div><div class="tile-ico">${ico}</div></div>`;

      const kg = (n) => Number(n || 0).toLocaleString("es-PE", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
      const bobAll = DATA.bobinas || [];
      const bobPeriodOk = (b) => BOB_PERIOD === "all"
        || (BOB_PERIOD === "today" && String(b.created_at || "").startsWith(todayStr))
        || (BOB_PERIOD === "month" && String(b.created_at || "").startsWith(monthStr));
      const bobActive = bobAll.filter(b => !b.voided && bobPeriodOk(b));
      const bobTotal = bobActive.reduce((a, b) => a + Number(b.weight || 0), 0);
      const bobState = (b) => b.status || "pendiente";
      const bobGood = bobActive.filter(b => bobState(b) === "buena");
      const bobBad = bobActive.filter(b => bobState(b) === "mala");
      const bobPending = bobActive.filter(b => bobState(b) === "pendiente");
      const bobGoodKg = bobGood.reduce((a, b) => a + Number(b.weight || 0), 0);
      const bobStyle = (b) => bobState(b) === "buena" ? "background:#dcfce7;color:#15803d;font-weight:700"
        : bobState(b) === "mala" ? "background:#fee2e2;color:#b91c1c;font-weight:700" : "background:#fef3c7";
      const bobList = bobAll.filter(b => bobPeriodOk(b) && (BOB_STATUS === "all" || (!b.voided && bobState(b) === BOB_STATUS)));
      const bobShown = bobList.slice(0, 500);
      const bobShownActive = bobShown.filter(b => !b.voided);
      const bobShownKg = bobShownActive.reduce((a, b) => a + Number(b.weight || 0), 0);
      const bobBase = (p) => `${String(p.measure || "").trim()} ${String(p.name || "").trim()}`.trim() || String(p.code || "");
      const bobNorm = (x) => String(x || "").toLowerCase().replace(/ /g, "").replace(/×/g, "x");
      const bobDup = {};
      DATA.products.forEach(p => { const l = bobNorm(bobBase(p)); bobDup[l] = (bobDup[l] || 0) + 1; });
      const bobProdLabel = (p) => (bobDup[bobNorm(bobBase(p))] > 1 && p.color) ? `${bobBase(p)} (${p.color})` : bobBase(p);
      const bobProds = [...DATA.products].sort((x, y) =>
        mkey(x).localeCompare(mkey(y), "es", { numeric: true }) || String(x.name).localeCompare(String(y.name), "es"));
      const bobCols = {};
      bobProds.forEach(p => { bobCols["p" + p.id] = { label: bobProdLabel(p), items: [] }; });
      [...bobActive].reverse().forEach(b => {
        const k = "p" + b.product_id;
        if (b.product_id && bobCols[k]) bobCols[k].items.push(b);
        else (bobCols.__otras = bobCols.__otras || { label: "Sin asignar / otras", items: [] }).items.push(b);
      });
      const bobGroups = {};
      bobProds.forEach(p => {
        const gk = mkey(p);
        if (!bobGroups[gk]) bobGroups[gk] = { label: mlabel(p), cols: [] };
        bobGroups[gk].cols.push("p" + p.id);
      });
      const bobBlocks = Object.keys(bobGroups).sort((a, b) => a.localeCompare(b, "es", { numeric: true })).map(gk => bobGroups[gk]);
      if (bobCols.__otras) bobBlocks.push({ label: "Sin asignar / otras", cols: ["__otras"] });
      const sumKg = (arr) => arr.reduce((t, b) => t + Number(b.weight || 0), 0);
      const bobRow = (b) => `
                    <tr style="${b.voided ? "opacity:.5;text-decoration:line-through" : ""}">
                      <td class="muted">${esc(b.created_at)}</td>
                      <td>${!b.product_id && !b.voided ? `<select class="bob-assign" data-ids="${b.id}" style="min-width:180px"><option value="">Asignar medida…</option>${bobProds.map(p => `<option value="${p.id}">${esc(bobProdLabel(p))}</option>`).join("")}</select>` : `<b>${esc((() => { const pr = DATA.products.find(x => x.id === b.product_id); return pr ? bobProdLabel(pr) : (b.measure || "—"); })())}</b>`}</td>
                      <td class="right"><b>${kg(b.weight)} kg</b></td>
                      <td>${esc(b.note || "—")}</td>
                      <td>${esc(b.actor)}</td>
                      <td>${b.voided ? "" : bobState(b) === "buena" ? `<span class="badge in">✔ Buena</span>` : bobState(b) === "mala" ? `<span class="badge out">✖ Mala</span>` : `<span class="badge low">⏳ Por verificar</span>`}${b.checked_by ? `<div class="muted">${esc(b.checked_by)} · ${esc(b.checked_at)}</div>` : ""}</td>
                      <td class="no-print" style="text-decoration:none"><div class="row-actions">${b.voided ? `<span class="badge out">ANULADA</span>` : `
                        ${bobState(b) !== "buena" ? `<button type="button" class="ok mini-btn bob-status-btn" data-id="${b.id}" data-status="buena">✔ Buena</button>` : ""}
                        ${bobState(b) !== "mala" ? `<button type="button" class="warn mini-btn bob-status-btn" data-id="${b.id}" data-status="mala">✖ Mala</button>` : ""}
                        ${isAdmin && bobState(b) !== "pendiente" ? `<button type="button" class="navy mini-btn bob-status-btn" data-id="${b.id}" data-status="pendiente">↺ Pendiente</button>` : ""}
                        ${isAdmin ? `<button type="button" class="danger mini-btn bob-void" data-id="${b.id}">Anular</button>` : ""}`}</div></td>
                    </tr>`;
      const bobColOf = (b) => (b.product_id && bobCols["p" + b.product_id]) ? "p" + b.product_id : "__otras";
      const bobListBlocks = bobBlocks.filter(g => g.cols[0] !== "__otras")
        .map(g => ({ label: g.label, items: bobShown.filter(b => g.cols.includes(bobColOf(b))) }))
        .filter(g => g.items.length);
      const bobOrphans = bobShown.filter(b => bobColOf(b) === "__otras");
      if (bobOrphans.length) bobListBlocks.push({ label: "Sin asignar / otras", items: bobOrphans });

      const prodOptions = DATA.products.map(p =>
        `<option value="${p.id}">[${esc(p.measure || "—")}] ${esc(p.code)} — ${esc(p.name)} (Stock: ${p.stock} ${esc(p.unit)})</option>`
      ).join("");

      $("app").innerHTML = `
        <div class="shell">
          <aside class="sidebar">
            <div class="side-logo">${brandLogoHtml("md")}</div>
            <div class="side-title">MENÚ</div>
            <button type="button" class="nav-btn ${ACTIVE_TAB === "home" ? "active" : ""}" data-tab="home">🏠 Inicio</button>
            <button type="button" class="nav-btn ${ACTIVE_TAB === "sheet" ? "active" : ""}" data-tab="sheet">📦 Inventario</button>
            <button type="button" class="nav-btn ${ACTIVE_TAB === "mov" ? "active" : ""}" data-tab="mov">✍️ Registrar con detalle</button>
            <button type="button" class="nav-btn ${ACTIVE_TAB === "hist" ? "active" : ""}" data-tab="hist">📋 Historial (${allMovsRaw.length})</button>
            <button type="button" class="nav-btn ${ACTIVE_TAB === "bob" ? "active" : ""}" data-tab="bob">⚖️ Bobinas (pesos)</button>
            ${isAdmin ? `<button type="button" class="nav-btn ${ACTIVE_TAB === "users" ? "active" : ""}" data-tab="users">👥 Usuarios</button>` : ""}
            <button type="button" class="nav-btn ${ACTIVE_TAB === "account" ? "active" : ""}" data-tab="account">🔑 Mi contraseña</button>
            <div class="side-title">OPCIONES</div>
            <a class="nav-btn" href="/api/export/products.csv">⬇️ Exportar Stock (.csv)</a>
            <a class="nav-btn" href="/api/export/movements.csv">⬇️ Exportar Movimientos (.csv)</a>
            <a class="nav-btn" href="/api/export/bobinas.csv">⬇️ Exportar Bobinas (.csv)</a>
            <button type="button" class="nav-btn" id="print-btn">🖨 Imprimir</button>
            <button type="button" class="nav-btn" id="logout">🚪 Cerrar sesión</button>
          </aside>
          <div class="main">
            <header class="topbar">
              <div><b>Fábrica Demo</b> <span class="muted">· Control de Producción e Inventario</span></div>
              <div>${saludo}, <b>${esc(ME.username)}</b> <span class="badge">${esc(ME.role)}</span> <span class="muted">· ${esc(hoy)}</span></div>
            </header>
            <section class="content">

        ${ACTIVE_TAB === "home" ? `
          <h3 class="page-title">Resumen</h3>
          <div class="tiles">
            ${tile("#29b6f6", `S/ ${money(ventasHoy)}`, "VENTAS DEL DÍA", "💵")}
            ${tile("#ef5350", `S/ ${money(ventasMes)}`, "VENTAS DEL MES", "🛍️")}
            ${tile("#66bb6a", `S/ ${money(totalMontoAll)}`, "TOTAL VENDIDO", "💰")}
            ${tile("#5c6bc0", lowCount, "PRODUCTOS CON STOCK BAJO", "⚠️")}
            ${tile("#26a69a", measureKeys.length, "MEDIDAS", "📏")}
            ${tile("#ffa726", DATA.products.length, "PRODUCTOS / ÍTEMS", "📦")}
            ${tile("#78909c", salesToday.length, "VENTAS REGISTRADAS HOY", "🧾")}
            ${tile("#ec407a", movsHoy, "MOVIMIENTOS DE HOY", "📋")}
          </div>
          <div class="card">
            <h3>Ventas de los últimos 14 días (S/)</h3>
            <div class="chart">
              ${chartDays.map(d => `
                <div class="bar-col" title="${esc(d.label)}: S/ ${money(d.total)}">
                  <div class="bar-val">${d.total > 0 ? money(d.total) : ""}</div>
                  <div class="bar-track"><div class="bar" style="height:${chartMax ? Math.max(3, Math.round(d.total / chartMax * 100)) : 3}%"></div></div>
                  <div class="bar-lab">${esc(d.label)}</div>
                </div>`).join("")}
            </div>
          </div>
          <div class="card">
            <h3>Stock por medida <span class="muted">(toca una medida para ver su inventario)</span></h3>
            <div class="stats">
              ${measureKeys.length ? measureKeys.map(k => {
                const g = groups[k];
                return `
                  <div class="stat measure-card" data-measure="${esc(k)}" style="cursor:pointer;border-top-color:${g.low ? "#be123c" : "#0284c7"}">
                    <div class="label-top">Medida ${g.low ? "· ⚠ stock bajo" : ""}</div>
                    <div class="num">${esc(g.label)}</div>
                    ${Object.entries(g.units).map(([u, n]) => `<div style="font-size:15px;margin-top:3px"><b style="font-size:18px">${n}</b> ${esc(u)}</div>`).join("")}
                    <div style="margin-top:6px;color:#6d28d9;font-weight:800;font-size:15px">Vendido: S/ ${money(g.monto)}</div>
                  </div>`;
              }).join("") : `<div class="muted">Aún no hay medidas. Crea la primera en Inventario.</div>`}
            </div>
          </div>
        ` : ""}

        ${ACTIVE_TAB === "sheet" ? `
          <div class="card">
            <div class="sheet-toolbar">
              <div class="row-actions">
                <button type="button" class="navy" id="toggle-new">${SHOW_NEW_FORM ? "✕ Cerrar formulario" : "+ Nueva Medida / Ítem"}</button>
                <span class="muted">Escribe la cantidad (y el precio si vendes) y presiona ➕ Entró (verde) o ➖ Vendí (naranja).</span>
              </div>
              <div class="toolbar-filters">
                <select id="filter-cat" style="width:195px">
                  <option value="ALL" ${FILTER_CAT === "ALL" ? "selected" : ""}>Todos los tipos</option>
                  ${CATEGORIAS.map(c => `<option value="${esc(c)}" ${FILTER_CAT === c ? "selected" : ""}>${esc(c)}</option>`).join("")}
                </select>
                <input id="filter-input" style="width:235px" value="${esc(FILTER_TEXT)}" placeholder="Buscar medida (14x22, 20x30, 26x40)..." />
              </div>
            </div>

            ${SHOW_NEW_FORM ? `
              <div class="new-panel">
                <h3>Agregar Fila a la Planilla</h3>
                <div class="grid">
                  <div><label>Código</label><input id="p-code" placeholder="BOL-20X30" /></div>
                  <div>
                    <label>Tipo</label>
                    <select id="p-cat">${CATEGORIAS.map(c => `<option value="${esc(c)}">${esc(c)}</option>`).join("")}</select>
                  </div>
                  <div><label>Producto / Insumo</label><input id="p-name" placeholder="Bolsa camiseta" /></div>
                  <div><label>Medida</label><input id="p-measure" placeholder="20x30" /></div>
                  <div><label>Color</label><input id="p-color" placeholder="Blanco" /></div>
                  <div>
                    <label>Unidad</label>
                    <select id="p-unit">${UNIDADES.map(u => `<option value="${esc(u)}">${esc(u)}</option>`).join("")}</select>
                  </div>
                  <div><label>Stock inicial</label><input id="p-stock" class="num-in" type="number" min="0" value="0" /></div>
                  <div><label>Mín. alerta</label><input id="p-min" class="num-in" type="number" min="0" value="0" /></div>
                  <div style="display:flex;align-items:flex-end"><button id="save-prod" class="ok" style="width:100%">Guardar fila</button></div>
                </div>
                <div id="prod-err" class="error"></div>
              </div>
            ` : ""}

            <div class="tabs" style="margin-bottom:10px">
              <button type="button" class="tab-btn ${FILTER_MEASURE === "ALL" ? "active" : ""}" data-measure="ALL">Todas las medidas</button>
              ${measureKeys.map(k => `<button type="button" class="tab-btn ${FILTER_MEASURE === k ? "active" : ""}" data-measure="${esc(k)}">${esc(groups[k].label)}</button>`).join("")}
            </div>

            <div class="sheet-wrap">
              <table class="sheet">
                <thead>
                  <tr>
                    <th class="center">#</th>
                    <th>Código</th>
                    <th>Medida</th>
                    <th>Producto / Insumo</th>
                    <th>Color</th>
                    <th>Unidad</th>
                    <th class="right">Stock Actual</th>
                    <th class="right">Vendido (S/)</th>
                    <th class="right">Mín.</th>
                    <th>Estado</th>
                    <th class="no-print">Acción Rápida</th>
                    ${isAdmin ? `<th class="center no-print">✕</th>` : ""}
                  </tr>
                </thead>
                <tbody>
                  ${sortedProducts.length ? sortedProducts.map((p, idx) => {
                    const isLow = Number(p.min_stock) > 0 && Number(p.stock) <= Number(p.min_stock);
                    const stats = perProduct[p.id] || { avance: 0, vendido: 0, monto: 0 };
                    const ro = isAdmin ? "" : "readonly";
                    const groupRow = (idx === 0 || mkey(sortedProducts[idx - 1]) !== mkey(p))
                      ? `<tr><td colspan="${isAdmin ? 12 : 11}" class="group-row">📏 Medida: ${esc(mlabel(p))}<span style="float:right;color:#6d28d9">Vendido en esta medida: S/ ${money(groups[mkey(p)].monto)}</span></td></tr>`
                      : "";
                    return `
                      ${groupRow}
                      <tr class="${isLow ? "row-low" : ""}">
                        <td class="center muted">${idx + 1}</td>
                        <td><input class="cell-input auto-cell row-code" data-id="${p.id}" ${ro} value="${esc(p.code)}" style="width:88px;font-weight:700" /></td>
                        <td><input class="cell-input auto-cell row-measure" data-id="${p.id}" ${ro} value="${esc(p.measure)}" style="width:76px;font-weight:800;color:#14225c" /></td>
                        <td><input class="cell-input auto-cell row-name" data-id="${p.id}" ${ro} value="${esc(p.name)}" style="min-width:125px" /></td>
                        <td><input class="cell-input auto-cell row-color" data-id="${p.id}" ${ro} value="${esc(p.color)}" style="width:80px" /></td>
                        <td>
                          <select class="cell-input auto-sel row-unit" data-id="${p.id}" ${isAdmin ? "" : "disabled"} style="min-width:88px">
                            ${p.unit && !UNIDADES.includes(p.unit) ? `<option value="${esc(p.unit)}" selected>${esc(p.unit)}</option>` : ""}
                            ${UNIDADES.map(u => `<option value="${esc(u)}" ${u === p.unit ? "selected" : ""}>${esc(u)}</option>`).join("")}
                          </select>
                        </td>
                        <td class="right"><b style="font-size:20px;color:${isLow ? '#be123c' : '#14225c'}">${p.stock}</b></td>
                        <td class="right" style="color:#6d28d9"><b>S/ ${money(stats.monto)}</b></td>
                        <td class="right"><input class="cell-input auto-cell cell-num row-min" data-id="${p.id}" ${ro} type="number" min="0" value="${p.min_stock}" style="width:58px" /></td>
                        <td>${isLow ? `<span class="badge low">Bajo</span>` : `<span class="badge">OK</span>`}</td>
                        <td class="no-print">
                          <div class="row-actions">
                            <input class="cell-num quick-qty" data-id="${p.id}" type="number" min="1" placeholder="Cantidad" style="width:84px;padding:4px 6px;font-size:12px;border-radius:6px" />
                            <input class="cell-num quick-price" data-id="${p.id}" type="number" min="0" step="0.01" placeholder="Precio S/" style="width:90px;padding:4px 6px;font-size:12px;border-radius:6px" />
                            <button type="button" class="ok step-btn quick-mov" data-id="${p.id}" data-kind="ENTRADA" data-reason="Avance de Producción">➕ Entró</button>
                            <button type="button" class="warn step-btn quick-mov" data-id="${p.id}" data-kind="SALIDA" data-reason="Venta / Despacho">➖ Vendí</button>
                          </div>
                        </td>
                        ${isAdmin ? `<td class="center no-print"><button type="button" class="danger mini-btn del-prod" data-id="${p.id}">✕</button></td>` : ""}
                      </tr>
                    `;
                  }).join("") : `<tr><td colspan="${isAdmin ? 12 : 11}" class="muted center" style="padding:20px">No hay medidas/ítems aún. Haz clic en <b>+ Nueva Medida / Ítem</b> para comenzar.</td></tr>`}
                </tbody>
              </table>
            </div>
          </div>
        ` : ""}

        ${ACTIVE_TAB === "bob" ? `
          <h3 class="page-title">⚖️ Bobinas que entran (pesos en kg)</h3>
          <div class="card no-print">
            <h3>Registrar bobinas</h3>
            <div class="grid">
              <div><label>Medida / producto</label><select id="b-measure"><option value="">— Elige la medida —</option>${bobProds.map(p => `<option value="${p.id}">${esc(bobProdLabel(p))}</option>`).join("")}</select></div>
              <div style="grid-column: span 2"><label>Pesos en kg (uno o varios)</label><input id="b-weights" placeholder="Ej. 25.4  26  24.8   (separa con espacios)" /></div>
              <div><label>Nota / Lote / Proveedor</label><input id="b-note" placeholder="Opcional" /></div>
              <div style="display:flex;align-items:flex-end"><button id="save-bob" class="navy" style="width:100%">Guardar bobinas</button></div>
            </div>
            <div class="muted" style="margin-top:8px">Las bobinas entran como «Por verificar». Cuando compruebes que el sello está bien, márcalas como <b>✔ Buena</b> en la lista de abajo. Las tablas salen de tu Inventario (una por medida).</div>
            <div id="bob-err" class="error"></div>
          </div>
          <div class="card no-print">
            <h3>➕ Agregar nueva medida</h3>
            <div class="grid">
              <div><label>Código</label><input id="bob-new-code" placeholder="BOB-30X50" /></div>
              <div><label>Nombre del producto</label><input id="bob-new-name" placeholder="Bolsa camiseta" /></div>
              <div><label>Medida</label><input id="bob-new-measure" placeholder="30x50" /></div>
              <div><label>Color</label><input id="bob-new-color" placeholder="Natural" /></div>
              <div><label>Unidad</label><select id="bob-new-unit"><option value="bobinas">Bobinas</option><option value="kg">Kg</option><option value="unidades">Unidades</option><option value="paquetes">Paquetes</option></select></div>
              <div style="display:flex;align-items:flex-end"><button type="button" id="bob-create-measure" class="ok" style="width:100%">Guardar nueva medida</button></div>
            </div>
            <div id="bob-new-error" class="error"></div>
            <div class="muted" style="margin-top:7px">La medida se agregará también al Inventario y aparecerá en el selector para registrar bobinas.</div>
          </div>

          <div class="tiles">
            ${tile("#26a69a", bobActive.length, "BOBINAS REGISTRADAS", "🧻")}
            ${tile("#29b6f6", `${kg(bobTotal)} kg`, "PESO TOTAL", "⚖️")}
            ${tile("#ffa726", bobPending.length, "POR VERIFICAR", "⏳")}
            ${tile("#66bb6a", `${bobGood.length} · ${kg(bobGoodKg)} kg`, "BUENAS", "✅")}
            ${tile("#ef5350", bobBad.length, "MALAS", "❌")}
          </div>
          <div class="card">
            <div class="sheet-toolbar">
              <h3 style="margin:0">Pesos por medida y producto (kg)</h3>
              <div class="toolbar-filters no-print">
                <span class="muted">Fechas:</span>
                <select id="bob-period" style="width:190px">
                  <option value="all" ${BOB_PERIOD === "all" ? "selected" : ""}>Todas las fechas</option>
                  <option value="month" ${BOB_PERIOD === "month" ? "selected" : ""}>Este mes</option>
                  <option value="today" ${BOB_PERIOD === "today" ? "selected" : ""}>Solo hoy</option>
                </select>
              </div>
            </div>
            <div class="muted" style="margin-bottom:8px">🟨 Por verificar &nbsp; 🟩 Buena &nbsp; 🟥 Mala</div>
            ${bobBlocks.length ? bobBlocks.map(g => {
              const rows = Math.max(5, ...g.cols.map(k => bobCols[k].items.length));
              return `
              <div class="bob-block">
                <div class="bob-title" style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap"><span>📏 Medida: ${esc(g.label)}</span>${g.cols[0] === "__otras" && bobCols.__otras.items.length ? `<span class="no-print" style="display:flex;gap:6px;align-items:center"><select id="bob-assign-all-sel" style="width:230px;padding:4px 6px;font-size:13px;min-height:0"><option value="">Asignar todas a…</option>${bobProds.map(p => `<option value="${p.id}">${esc(bobProdLabel(p))}</option>`).join("")}</select><button type="button" class="navy mini-btn bob-assign-all" data-ids="${bobCols.__otras.items.map(b => b.id).join(",")}">Asignar</button></span>` : ""}</div>
                <div class="sheet-wrap">
                  <table class="sheet bob-grid">
                    <thead><tr><th class="center">N°</th>${g.cols.map(k => `<th class="center">${esc(bobCols[k].label)}</th>`).join("")}</tr></thead>
                    <tbody>
                      ${Array.from({ length: rows }, (_, i) => `<tr><td class="bob-n">${i + 1}</td>${g.cols.map(k => {
                        const b = bobCols[k].items[i];
                        return `<td class="right" ${b ? `style="${bobStyle(b)}" title="${esc(b.created_at)}${b.note ? " · " + esc(b.note) : ""}"` : ""}>${b ? kg(b.weight) : ""}</td>`;
                      }).join("")}</tr>`).join("")}
                    </tbody>
                    <tfoot>
                      <tr><td></td>${g.cols.map(k => `<td class="right">${bobCols[k].items.length} bobina(s)</td>`).join("")}</tr>
                      <tr><td></td>${g.cols.map(k => `<td class="right">Total: ${kg(sumKg(bobCols[k].items))} kg</td>`).join("")}</tr>
                      <tr><td></td>${g.cols.map(k => `<td class="right" style="color:#15803d">✔ ${kg(sumKg(bobCols[k].items.filter(b => bobState(b) === "buena")))} kg</td>`).join("")}</tr>
                    </tfoot>
                  </table>
                </div>
              </div>`;
            }).join("") : `<div class="muted">Aún no hay medidas. Créalas en Inventario y aparecerán aquí.</div>`}
          </div>

          <div class="card">
            <div class="sheet-toolbar">
              <h3 style="margin:0">Bobinas registradas</h3>
              <div class="toolbar-filters no-print">
              <select id="bob-status" style="width:210px">
                <option value="all" ${BOB_STATUS === "all" ? "selected" : ""}>Todas</option>
                <option value="pendiente" ${BOB_STATUS === "pendiente" ? "selected" : ""}>Solo por verificar</option>
                <option value="buena" ${BOB_STATUS === "buena" ? "selected" : ""}>Solo buenas</option>
                <option value="mala" ${BOB_STATUS === "mala" ? "selected" : ""}>Solo malas</option>
              </select>
              </div>
            </div>
            ${bobListBlocks.length ? bobListBlocks.map(g => {
              const act = g.items.filter(b => !b.voided);
              return `
              <div class="bob-block">
                <div class="bob-title" style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap"><span>📏 Medida: ${esc(g.label)}</span><span class="muted">${act.length} bobina(s) · ${kg(sumKg(act))} kg</span></div>
                <div class="sheet-wrap">
                  <table class="sheet">
                    <thead><tr><th>Fecha</th><th>Producto</th><th class="right">Peso</th><th>Nota</th><th>Usuario</th><th>Verificación</th><th class="no-print">Acción</th></tr></thead>
                    <tbody>${g.items.map(bobRow).join("")}</tbody>
                    <tfoot><tr><td colspan="2">Total · ${act.length} bobina(s)</td><td class="right">${kg(sumKg(act))} kg</td><td colspan="4"></td></tr></tfoot>
                  </table>
                </div>
              </div>`;
            }).join("") + `<div style="font-weight:900;color:var(--navy);padding:4px 2px">Total mostrado · ${bobShownActive.length} bobina(s) · ${kg(bobShownKg)} kg</div>`
            : `<div class="muted center" style="padding:16px">No hay bobinas para este filtro.</div>`}
          </div>
        ` : ""}

        ${ACTIVE_TAB === "mov" ? `
          <div class="card">
            <h3>Registrar Avance de Producción, Venta o Salida con Detalle</h3>
            <div class="grid">
              <div><label>Medida / Producto</label><select id="m-prod">${prodOptions || "<option value=''>Crea una medida primero</option>"}</select></div>
              <div><label>Tipo</label>
                <select id="m-kind">
                  <option value="ENTRADA">ENTRADA (+ Avance / Producción)</option>
                  <option value="SALIDA">SALIDA (- Venta / Consumo / Salida)</option>
                </select>
              </div>
              <div><label>Cantidad Exacta</label><input id="m-qty" class="num-in" type="number" min="1" placeholder="Ej. 50" /></div>
              <div><label>Motivo</label><select id="m-reason">${reasonOptions("ENTRADA")}</select></div>
              <div><label>Nota / Cliente / Lote</label><input id="m-note" placeholder="Ej. Cliente / Lote 05" /></div>
              <div><label>Precio por unidad (S/) — solo ventas</label><input id="m-price" class="num-in" type="number" min="0" step="0.01" placeholder="Ej. 12.50" /></div>
              <div style="display:flex;align-items:flex-end"><button id="save-mov" class="navy" style="width:100%">Guardar registro</button></div>
            </div>
            <div id="mov-err" class="error"></div>
          </div>
        ` : ""}

        ${ACTIVE_TAB === "hist" ? `
          <div class="card">
            <div class="sheet-toolbar">
              <h3 style="margin:0">Historial Detallado de Avances, Entradas y Ventas</h3>
              <div class="toolbar-filters">
                <select id="mov-filter-kind" style="width:185px">
                  <option value="ALL" ${MOV_FILTER_KIND === "ALL" ? "selected" : ""}>Todos</option>
                  <option value="ENTRADA" ${MOV_FILTER_KIND === "ENTRADA" ? "selected" : ""}>Solo ENTRADAS (+)</option>
                  <option value="SALIDA" ${MOV_FILTER_KIND === "SALIDA" ? "selected" : ""}>Solo SALIDAS (-)</option>
                </select>
                <input id="mov-filter-text" style="width:235px" value="${esc(MOV_FILTER_TEXT)}" placeholder="Filtrar código, motivo, cliente..." />
              </div>
            </div>
            <div class="sheet-wrap">
              <table class="sheet">
                <thead>
                  <tr>
                    <th>Fecha</th><th>Tipo</th><th>Código</th><th>Producto</th>
                    <th class="right">Cantidad</th><th class="right">Precio (S/)</th><th class="right">Total (S/)</th><th>Unidad</th><th>Motivo</th><th>Nota / Cliente</th><th>Usuario</th>${isAdmin ? `<th class="no-print">Acción</th>` : ""}
                  </tr>
                </thead>
                <tbody>
                  ${filteredMovs.length ? filteredMovs.slice(0, 1000).map(m => `
                    <tr style="${m.voided ? "opacity:.5;text-decoration:line-through" : ""}">
                      <td class="muted">${esc(m.created_at)}</td>
                      <td><span class="badge ${m.kind === "ENTRADA" ? "in" : "out"}">${esc(m.kind)}</span></td>
                      <td><b>${esc(m.code)}</b></td>
                      <td>${esc(m.name)}</td>
                      <td class="right"><b>${m.kind === "ENTRADA" ? "+" : "-"}${m.qty}</b></td>
                      <td class="right">${Number(m.unit_price) > 0 ? money(m.unit_price) : "—"}</td>
                      <td class="right"><b>${Number(m.unit_price) > 0 ? money(m.qty * m.unit_price) : "—"}</b></td>
                      <td>${esc(m.unit)}</td>
                      <td>${esc(m.reason)}</td>
                      <td>${esc(m.note || "—")}</td>
                      <td>${esc(m.actor)}</td>
                      ${isAdmin ? `<td class="no-print" style="text-decoration:none">${m.voided ? `<span class="badge out">ANULADO${m.voided_by ? " por " + esc(m.voided_by) : ""}</span>` : `<button type="button" class="danger mini-btn void-btn" data-id="${m.id}">Anular</button>`}</td>` : ""}
                    </tr>
                  `).join("") : `<tr><td colspan="${isAdmin ? 12 : 11}" class="muted center" style="padding:16px">Sin movimientos para este filtro.</td></tr>`}
                </tbody>
              </table>
            </div>
            ${filteredMovs.length > 1000 ? `<div class="muted" style="margin-top:8px">Mostrando 1000 de ${filteredMovs.length}. Usa el filtro o exporta el CSV para ver todo.</div>` : ""}
          </div>
        ` : ""}

        ${isAdmin && ACTIVE_TAB === "users" ? `
          <div class="card">
            <h3>Usuarios del Sistema</h3>
            <div class="grid" style="margin-bottom:8px">
              <div><label>Nuevo usuario</label><input id="nu" placeholder="produccion1" /></div>
              <div><label>Contraseña (mín. 8)</label><input id="np" type="password" placeholder="••••••••" /></div>
              <div><label>Rol</label><select id="nr"><option value="operador">operador</option><option value="admin">admin</option></select></div>
              <div style="display:flex;align-items:flex-end"><button id="add-user" class="navy" style="width:100%">Crear usuario</button></div>
            </div>
            <div id="user-err" class="error"></div>
            <div class="sheet-wrap" style="margin-top:10px">
              <table class="sheet">
                <thead><tr><th>Usuario</th><th>Rol</th><th>Estado</th><th>Acciones</th></tr></thead>
                <tbody>
                  ${DATA.users.map(u => `
                    <tr>
                      <td><b>${esc(u.username)}</b></td>
                      <td>${esc(u.role)}</td>
                      <td>${u.active ? `<span class="badge in">Activo</span>` : `<span class="badge out">Desactivado</span>`}</td>
                      <td><div class="row-actions">
                        <button type="button" class="navy mini-btn user-reset" data-id="${u.id}" data-name="${esc(u.username)}">Cambiar contraseña</button>
                        ${u.id !== ME.id ? `<button type="button" class="${u.active ? "danger" : "ok"} mini-btn user-toggle" data-id="${u.id}" data-name="${esc(u.username)}">${u.active ? "Desactivar" : "Activar"}</button>` : ""}
                      </div></td>
                    </tr>`).join("")}
                </tbody>
              </table>
            </div>
          </div>
        ` : ""}
        ${ACTIVE_TAB === "account" ? `
          <div class="card" style="max-width:520px">
            <h3>Cambiar mi contraseña</h3>
            <div style="display:grid;gap:12px">
              <div><label>Contraseña actual</label><input id="pw-old" type="password" /></div>
              <div><label>Nueva contraseña (mín. 8 caracteres)</label><input id="pw-new" type="password" /></div>
              <div><label>Repite la nueva contraseña</label><input id="pw-new2" type="password" /></div>
              <button id="pw-save" class="navy">Guardar contraseña</button>
            </div>
            <div id="pw-err" class="error"></div>
          </div>
        ` : ""}

            </section>
          </div>
        </div>
      `;

      $("print-btn").onclick = () => window.print();
      $("logout").onclick = async () => {
        await api("/api/logout", { method: "POST" });
        if (SHUTDOWN) {
          $("app").innerHTML = `<div class="card" style="max-width:480px;margin:80px auto;text-align:center"><h2 style="font-size:22px">👋 Sistema cerrado</h2><p class="muted" style="font-size:14px">Se guardó un respaldo y el programa se apagó. Ya puedes cerrar esta pestaña.</p></div>`;
          setTimeout(() => window.close(), 1500);
          return;
        }
        await loadSession();
      };

      document.querySelectorAll(".nav-btn[data-tab]").forEach(btn => {
        btn.onclick = () => {
          ACTIVE_TAB = btn.dataset.tab;
          renderDashboard();
        };
      });

      document.querySelectorAll("[data-measure]").forEach(el => {
        el.onclick = () => {
          const k = el.dataset.measure;
          FILTER_MEASURE = (k === "ALL" || FILTER_MEASURE === k) ? "ALL" : k;
          ACTIVE_TAB = "sheet";
          renderDashboard();
        };
      });

      if ($("toggle-new")) {
        $("toggle-new").onclick = () => {
          SHOW_NEW_FORM = !SHOW_NEW_FORM;
          renderDashboard();
        };
      }

      if ($("filter-cat")) {
        $("filter-cat").onchange = (e) => { FILTER_CAT = e.target.value; renderDashboard(); };
      }

      if ($("filter-input")) {
        $("filter-input").oninput = (e) => {
          FILTER_TEXT = e.target.value;
          renderDashboard();
          const inp = $("filter-input");
          inp.focus();
          inp.setSelectionRange(inp.value.length, inp.value.length);
        };
      }

      if ($("mov-filter-kind")) {
        $("mov-filter-kind").onchange = (e) => { MOV_FILTER_KIND = e.target.value; renderDashboard(); };
      }

      if ($("mov-filter-text")) {
        $("mov-filter-text").oninput = (e) => {
          MOV_FILTER_TEXT = e.target.value;
          renderDashboard();
          const inp = $("mov-filter-text");
          inp.focus();
          inp.setSelectionRange(inp.value.length, inp.value.length);
        };
      }

      if ($("m-kind")) {
        $("m-kind").onchange = () => { $("m-reason").innerHTML = reasonOptions($("m-kind").value); };
      }

      if ($("save-prod")) {
        $("save-prod").onclick = async () => {
          $("prod-err").textContent = "";
          try {
            await api("/api/products", {
              method: "POST",
              body: {
                code: $("p-code").value.trim(),
                category: $("p-cat").value,
                name: $("p-name").value.trim(),
                measure: $("p-measure").value.trim(),
                color: $("p-color").value.trim(),
                unit: $("p-unit").value.trim() || "paquetes",
                stock: Number($("p-stock").value || 0),
                min_stock: Number($("p-min").value || 0),
              },
            });
            SHOW_NEW_FORM = false;
            notify("✓ Fila agregada");
            await loadDashboard();
          } catch (e) { $("prod-err").textContent = e.message; }
        };
      }

      document.querySelectorAll(".auto-cell").forEach(inp => {
        inp.onkeydown = (e) => { if (e.key === "Enter") inp.blur(); };
        inp.onchange = () => autoSaveRow(Number(inp.dataset.id));
      });

      document.querySelectorAll(".auto-sel").forEach(sel => {
        sel.onchange = () => autoSaveRow(Number(sel.dataset.id));
      });

      document.querySelectorAll(".quick-mov").forEach(btn => {
        btn.onclick = () => {
          const id = Number(btn.dataset.id);
          const qty = Number(document.querySelector(`.quick-qty[data-id="${id}"]`).value || 0);
          const price = Number(document.querySelector(`.quick-price[data-id="${id}"]`).value || 0);
          const prod = DATA.products.find(p => p.id === id);
          const nombre = prod ? `${prod.measure || ""} ${prod.name}`.trim() : "";
          if (!qty || qty <= 0) { notify("Escribe la cantidad primero", true); return; }
          if (btn.dataset.kind === "SALIDA") {
            if (!price || price <= 0) { notify("Escribe el precio de venta", true); return; }
            if (!confirm(`¿Confirmas la venta?\n\n${nombre}\nCantidad: ${qty}\nPrecio: S/ ${money(price)} c/u\nTotal: S/ ${money(qty * price)}`)) return;
          } else {
            if (!confirm(`¿Confirmas que entraron ${qty} de ${nombre}?`)) return;
          }
          quickMovement(id, btn.dataset.kind, qty, "Registro rápido", btn.dataset.reason || null, price);
        };
      });


      document.querySelectorAll(".void-btn").forEach(btn => {
        btn.onclick = async () => {
          const id = Number(btn.dataset.id);
          const m = allMovsRaw.find(x => x.id === id);
          if (!m) return;
          if (!confirm(`¿Anular este movimiento?\n\n${m.kind === "ENTRADA" ? "Entrada" : "Salida"} de ${m.qty} — ${m.code} ${m.name}\n\nEl stock se corregirá automáticamente.`)) return;
          try {
            await api("/api/movements/void", { method: "POST", body: { id } });
            notify("✓ Movimiento anulado");
            await loadDashboard();
          } catch (e) { notify(e.message, true); }
        };
      });

      document.querySelectorAll(".user-reset").forEach(btn => {
        btn.onclick = async () => {
          const np = prompt(`Nueva contraseña para ${btn.dataset.name} (mínimo 8 caracteres):`);
          if (!np) return;
          try {
            await api("/api/users/update", { method: "POST", body: { id: Number(btn.dataset.id), action: "reset", new_password: np } });
            notify("✓ Contraseña cambiada");
          } catch (e) { notify(e.message, true); }
        };
      });

      document.querySelectorAll(".user-toggle").forEach(btn => {
        btn.onclick = async () => {
          if (!confirm(`¿${btn.textContent} a ${btn.dataset.name}?`)) return;
          try {
            await api("/api/users/update", { method: "POST", body: { id: Number(btn.dataset.id), action: "toggle" } });
            notify("✓ Listo");
            await loadDashboard();
          } catch (e) { notify(e.message, true); }
        };
      });

      if ($("pw-save")) {
        $("pw-save").onclick = async () => {
          $("pw-err").textContent = "";
          if ($("pw-new").value !== $("pw-new2").value) { $("pw-err").textContent = "Las contraseñas nuevas no coinciden"; return; }
          try {
            await api("/api/password", { method: "POST", body: { old_password: $("pw-old").value, new_password: $("pw-new").value } });
            notify("✓ Contraseña cambiada");
            ACTIVE_TAB = "home";
            await loadDashboard();
          } catch (e) { $("pw-err").textContent = e.message; }
        };
      }

      if ($("bob-period")) {
        $("bob-period").onchange = (e) => { BOB_PERIOD = e.target.value; renderDashboard(); };
      }

      if ($("save-bob")) {
        $("save-bob").onclick = async () => {
          $("bob-err").textContent = "";
          const productId = Number($("b-measure").value) || null;
          const label = $("b-measure").options[$("b-measure").selectedIndex].text;
          if (!productId) { $("bob-err").textContent = "Elige la medida / producto antes de guardar"; return; }
          const weights = $("b-weights").value.trim().split(/[\\s;]+/).filter(Boolean).map(s => Number(s.replace(",", ".")));
          if (!weights.length || weights.some(w => !isFinite(w) || w <= 0)) { $("bob-err").textContent = "Revisa los pesos: usa números mayores a 0, separados por espacios"; return; }
          const total = weights.reduce((a, w) => a + w, 0);
          if (!confirm(`¿Guardar ${weights.length} bobina(s)${productId ? " de " + label : ""}?\n\nPeso total: ${kg(total)} kg`)) return;
          try {
            await api("/api/bobinas", { method: "POST", body: { product_id: productId, weights, note: $("b-note").value.trim() } });
            notify(`✓ ${weights.length} bobina(s) guardada(s) · ${kg(total)} kg`);
            await loadDashboard();
          } catch (e) { $("bob-err").textContent = e.message; }
        };
      }

      if ($("bob-create-measure")) {
        $("bob-create-measure").onclick = async () => {
          const err = $("bob-new-error");
          err.textContent = "";
          const code = $("bob-new-code").value.trim();
          const name = $("bob-new-name").value.trim();
          const measure = $("bob-new-measure").value.trim();
          const color = $("bob-new-color").value.trim();
          const unit = $("bob-new-unit").value;
          if (!code || !name || !measure) {
            err.textContent = "Completa el código, nombre del producto y medida.";
            return;
          }
          try {
            await api("/api/products", {
              method: "POST",
              body: { code, category: "Insumo / Materia Prima", name, measure, color, unit, stock: 0, min_stock: 0 }
            });
            notify("✓ Nueva medida agregada al Inventario");
            await loadDashboard();
          } catch (e) {
            err.textContent = e.message;
          }
        };
      }

      if ($("bob-status")) {
        $("bob-status").onchange = (e) => { BOB_STATUS = e.target.value; renderDashboard(); };
      }

      document.querySelectorAll(".bob-status-btn").forEach(btn => {
        btn.onclick = async () => {
          const b = (DATA.bobinas || []).find(x => x.id === Number(btn.dataset.id));
          if (!b) return;
          const st = btn.dataset.status;
          if (st !== "buena" && !confirm(`¿Marcar esta bobina (${b.measure ? b.measure + " · " : ""}${kg(b.weight)} kg) como ${st === "mala" ? "MALA" : "pendiente de verificar"}?`)) return;
          try {
            await api("/api/bobinas/status", { method: "POST", body: { id: b.id, status: st } });
            notify(st === "buena" ? "✔ Bobina marcada como buena" : st === "mala" ? "✖ Bobina marcada como mala" : "↺ Vuelve a pendiente");
            await loadDashboard();
          } catch (e) { notify(e.message, true); }
        };
      });

      document.querySelectorAll(".bob-void").forEach(btn => {
        btn.onclick = async () => {
          const b = (DATA.bobinas || []).find(x => x.id === Number(btn.dataset.id));
          if (!b) return;
          if (!confirm(`¿Anular esta bobina?\n\n${b.measure ? b.measure + " · " : ""}${kg(b.weight)} kg`)) return;
          try {
            await api("/api/bobinas/void", { method: "POST", body: { id: b.id } });
            notify("✓ Bobina anulada");
            await loadDashboard();
          } catch (e) { notify(e.message, true); }
        };
      });

      const assignBob = async (ids, pid) => {
        try {
          await api("/api/bobinas/assign", { method: "POST", body: { ids, product_id: pid } });
          notify(`✓ ${ids.length} bobina(s) asignada(s)`);
          await loadDashboard();
        } catch (e) { notify(e.message, true); }
      };
      document.querySelectorAll(".bob-assign").forEach(sel => {
        sel.onchange = () => {
          const pid = Number(sel.value);
          if (!pid) return;
          assignBob(String(sel.dataset.ids).split(",").map(Number), pid);
        };
      });
      document.querySelectorAll(".bob-assign-all").forEach(btn => {
        btn.onclick = () => {
          const sel = $("bob-assign-all-sel");
          const pid = Number(sel.value);
          if (!pid) { notify("Elige la medida primero", true); return; }
          const ids = String(btn.dataset.ids).split(",").map(Number);
          if (!confirm(`¿Asignar ${ids.length} bobina(s) a ${sel.options[sel.selectedIndex].text}?`)) return;
          assignBob(ids, pid);
        };
      });

      document.querySelectorAll(".del-prod").forEach(btn => {
        btn.onclick = async () => {
          if (!confirm("¿Eliminar esta fila y su historial?")) return;
          try {
            await api("/api/products", { method: "DELETE", body: { id: Number(btn.dataset.id) } });
            notify("Fila eliminada");
            await loadDashboard();
          } catch (e) { notify(e.message, true); }
        };
      });

      if ($("save-mov")) {
        $("save-mov").onclick = async () => {
          $("mov-err").textContent = "";
          try {
            await api("/api/movements", {
              method: "POST",
              body: {
                product_id: Number($("m-prod").value),
                kind: $("m-kind").value,
                qty: Number($("m-qty").value),
                reason: $("m-reason").value,
                note: $("m-note").value.trim(),
                unit_price: Number($("m-price").value || 0),
              },
            });
            notify("✓ Registro guardado");
            ACTIVE_TAB = "sheet";
            await loadDashboard();
          } catch (e) { $("mov-err").textContent = e.message; }
        };
      }

      if (isAdmin && $("add-user")) {
        $("add-user").onclick = async () => {
          $("user-err").textContent = "";
          try {
            await api("/api/users", {
              method: "POST",
              body: { username: $("nu").value.trim(), password: $("np").value, role: $("nr").value },
            });
            notify("✓ Usuario creado");
            await loadDashboard();
          } catch (e) { $("user-err").textContent = e.message; }
        };
      }
    }

    loadSession().catch(e => { $("app").innerHTML = `<div class="card error">${esc(e.message)}</div>`; });
  </script>
</body>
</html>
""".replace("__MOTIVOS_IN__", json.dumps(MOTIVOS_ENTRADA, ensure_ascii=False)).replace(
    "__MOTIVOS_OUT__", json.dumps(MOTIVOS_SALIDA, ensure_ascii=False)
).replace("__UNIDADES__", json.dumps(UNIDADES_FABRICA, ensure_ascii=False)).replace(
    "__CATEGORIAS__", json.dumps(CATEGORIAS_FABRICA, ensure_ascii=False)
).replace("__USE_FILE__", "true" if USE_CUSTOM_LOGO_FILE else "false").replace(
    "__APAGAR__", "true" if APAGAR_AL_CERRAR_SESION else "false"
)


def _application(environ, start_response):
    path = environ.get("PATH_INFO", "/")
    method = environ.get("REQUEST_METHOD", "GET").upper()

    if path == "/logo.png" and method == "GET":
        if os.path.isfile(LOGO_PATH):
            with open(LOGO_PATH, "rb") as f:
                data = f.read()
            start_response("200 OK", [("Content-Type", "image/png"), ("Content-Length", str(len(data)))])
            return [data]
        data = base64.b64decode(LOGO_B64)
        start_response("200 OK", [("Content-Type", "image/png"), ("Content-Length", str(len(data))), ("Cache-Control", "max-age=86400")])
        return [data]

    if path == "/" and method == "GET":
        return html_response(start_response, HTML_PAGE)

    if path == "/api/me" and method == "GET":
        user = get_current_user(environ)
        with get_db() as conn:
            c = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        return json_response(start_response, {"user": user, "needs_setup": c == 0})

    if path == "/api/setup" and method == "POST":
        with get_db() as conn:
            if conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"] > 0:
                return json_response(start_response, {"error": "Ya existe un administrador"}, "400 Bad Request")
            data = read_json(environ)
            u, p = (data.get("username") or "").strip(), data.get("password") or ""
            if len(u) < 2 or len(p) < 8:
                return json_response(start_response, {"error": "Usuario (mín. 2) y contraseña (mín. 8) requeridos"}, "400 Bad Request")
            cur = conn.execute("INSERT INTO users (username, password_hash, role) VALUES (?, ?, 'admin')", (u, hash_pw(p)))
            tok = secrets.token_urlsafe(24)
            SESSIONS[tok] = {"user_id": cur.lastrowid}
            return json_response(start_response, {"ok": True}, extra_headers=[("Set-Cookie", f"fabrica_session={tok}; HttpOnly; Path=/; SameSite=Lax")])

    if path == "/api/login" and method == "POST":
        data = read_json(environ)
        u, p = (data.get("username") or "").strip(), data.get("password") or ""
        with get_db() as conn:
            row = conn.execute("SELECT id, password_hash, active FROM users WHERE username = ?", (u,)).fetchone()
            if not row or not verify_pw(p, row["password_hash"]):
                return json_response(start_response, {"error": "Credenciales inválidas"}, "401 Unauthorized")
            if not row["active"]:
                return json_response(start_response, {"error": "Este usuario está desactivado"}, "403 Forbidden")
            tok = secrets.token_urlsafe(24)
            SESSIONS[tok] = {"user_id": row["id"]}
            return json_response(start_response, {"ok": True}, extra_headers=[("Set-Cookie", f"fabrica_session={tok}; HttpOnly; Path=/; SameSite=Lax")])

    if path == "/api/logout" and method == "POST":
        was_logged = get_current_user(environ)
        cookie = SimpleCookie()
        try:
            cookie.load(environ.get("HTTP_COOKIE", ""))
            if "fabrica_session" in cookie:
                SESSIONS.pop(cookie["fabrica_session"].value, None)
        except Exception:
            pass
        resp = json_response(start_response, {"ok": True}, extra_headers=[("Set-Cookie", "fabrica_session=; HttpOnly; Path=/; Max-Age=0; SameSite=Lax")])
        if APAGAR_AL_CERRAR_SESION and was_logged:
            threading.Thread(target=apagar_servidor, daemon=True).start()
        return resp

    user = get_current_user(environ)
    if not user:
        return json_response(start_response, {"error": "No autenticado"}, "401 Unauthorized")

    if path == "/api/export/products.csv" and method == "GET":
        with get_db() as conn:
            prods = conn.execute("SELECT code, category, name, measure, color, unit, stock, min_stock, updated_at FROM products ORDER BY id DESC").fetchall()
        return csv_response(
            start_response,
            "productos_demo.csv",
            ["Codigo", "Tipo_Item", "Producto", "Medida", "Color", "Unidad", "Stock", "Stock_Minimo", "Actualizado"],
            [[p["code"], p["category"], p["name"], p["measure"], p["color"], p["unit"], p["stock"], p["min_stock"], p["updated_at"]] for p in prods],
        )

    if path == "/api/export/movements.csv" and method == "GET":
        with get_db() as conn:
            movs = conn.execute(
                """
                SELECT m.created_at, m.kind, p.code, p.category, p.name, m.qty, p.unit, m.reason, m.note, m.actor, m.unit_price, m.voided
                FROM movements m
                JOIN products p ON p.id = m.product_id
                ORDER BY m.id DESC
                """
            ).fetchall()
        return csv_response(
            start_response,
            "movimientos_demo.csv",
            ["Fecha", "Tipo", "Codigo", "Tipo_Item", "Producto", "Cantidad", "Unidad", "Motivo", "Nota", "Usuario", "Precio_Unitario", "Total", "Estado"],
            [[m["created_at"], m["kind"], m["code"], m["category"], m["name"], m["qty"], m["unit"], m["reason"], m["note"], m["actor"], fmt_money(m["unit_price"]), fmt_money(m["qty"] * m["unit_price"]), "ANULADO" if m["voided"] else ""] for m in movs],
        )

    if path == "/api/dashboard" and method == "GET":
        with get_db() as conn:
            products = [dict(r) for r in conn.execute("SELECT * FROM products ORDER BY id DESC").fetchall()]
            all_movements = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT m.*, p.code, p.category, p.name, p.unit
                    FROM movements m
                    JOIN products p ON p.id = m.product_id
                    ORDER BY m.id DESC
                    """
                ).fetchall()
            ]
            users = [dict(r) for r in conn.execute("SELECT id, username, role, active FROM users ORDER BY username").fetchall()]
            bobinas = [dict(r) for r in conn.execute("SELECT * FROM bobinas ORDER BY id DESC").fetchall()]
        return json_response(
            start_response,
            {
                "products": products,
                "movements": all_movements[:100],
                "all_movements": all_movements,
                "users": users,
                "bobinas": bobinas,
            },
        )

    if path == "/api/products" and method == "POST":
        data = read_json(environ)
        code = (data.get("code") or "").strip()
        category = (data.get("category") or "Producto Terminado").strip() or "Producto Terminado"
        name = (data.get("name") or "").strip()
        unit = (data.get("unit") or "paquetes").strip() or "paquetes"
        stock = max(0, to_int(data.get("stock")))
        min_stock = max(0, to_int(data.get("min_stock")))
        if not code or not name:
            return json_response(start_response, {"error": "Código y nombre son obligatorios"}, "400 Bad Request")
        with get_db() as conn:
            try:
                cur = conn.execute(
                    f"""
                    INSERT INTO products (code, category, name, measure, color, unit, stock, min_stock, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, {NOW_LIMA})
                    """,
                    (code, category, name, (data.get("measure") or "").strip(), (data.get("color") or "").strip(), unit, stock, min_stock),
                )
                if stock > 0:
                    conn.execute(
                        f"INSERT INTO movements (product_id, kind, qty, reason, note, actor, created_at) "
                        f"VALUES (?, 'ENTRADA', ?, 'Stock inicial', 'Alta en planilla', ?, {NOW_LIMA})",
                        (cur.lastrowid, stock, user["username"]),
                    )
            except sqlite3.IntegrityError:
                return json_response(start_response, {"error": "Ya existe un producto con ese código"}, "400 Bad Request")
        return json_response(start_response, {"ok": True})

    if path == "/api/products" and method == "PUT":
        data = read_json(environ)
        if user["role"] != "admin":
            return json_response(start_response, {"error": "Solo el administrador puede editar los datos del producto"}, "403 Forbidden")
        pid = data.get("id")
        code = (data.get("code") or "").strip()
        category = (data.get("category") or "Producto Terminado").strip() or "Producto Terminado"
        name = (data.get("name") or "").strip()
        unit = (data.get("unit") or "paquetes").strip() or "paquetes"
        min_stock = max(0, to_int(data.get("min_stock")))
        if not pid or not code or not name:
            return json_response(start_response, {"error": "Datos incompletos para editar"}, "400 Bad Request")
        with get_db() as conn:
            try:
                conn.execute(
                    f"""
                    UPDATE products
                    SET code = ?, category = ?, name = ?, measure = ?, color = ?, unit = ?, min_stock = ?, updated_at = {NOW_LIMA}
                    WHERE id = ?
                    """,
                    (code, category, name, (data.get("measure") or "").strip(), (data.get("color") or "").strip(), unit, min_stock, pid),
                )
            except sqlite3.IntegrityError:
                return json_response(start_response, {"error": "Ese código ya pertenece a otro producto"}, "400 Bad Request")
        return json_response(start_response, {"ok": True})

    if path == "/api/products" and method == "DELETE":
        if user["role"] != "admin":
            return json_response(start_response, {"error": "Solo el administrador puede eliminar productos"}, "403 Forbidden")
        pid = read_json(environ).get("id")
        with get_db() as conn:
            conn.execute("DELETE FROM products WHERE id = ?", (pid,))
        return json_response(start_response, {"ok": True})

    if path == "/api/movements" and method == "POST":
        data = read_json(environ)
        pid = data.get("product_id")
        kind = data.get("kind")
        qty = to_int(data.get("qty"))
        reason = (data.get("reason") or "").strip()
        note = (data.get("note") or "").strip()
        unit_price = round(max(0.0, to_float(data.get("unit_price"))), 2) if kind == "SALIDA" else 0.0
        if kind not in ("ENTRADA", "SALIDA") or qty <= 0 or not reason:
            return json_response(start_response, {"error": "Selecciona producto, tipo, cantidad mayor a 0 y motivo"}, "400 Bad Request")
        with get_db() as conn:
            delta = qty if kind == "ENTRADA" else -qty
            # Actualización atómica: solo se aplica si el stock resultante no es negativo
            cur = conn.execute(
                f"UPDATE products SET stock = stock + ?, updated_at = {NOW_LIMA} "
                "WHERE id = ? AND stock + ? >= 0",
                (delta, pid, delta),
            )
            if cur.rowcount == 0:
                prod = conn.execute("SELECT stock, unit FROM products WHERE id = ?", (pid,)).fetchone()
                if not prod:
                    return json_response(start_response, {"error": "Producto no encontrado"}, "404 Not Found")
                return json_response(
                    start_response,
                    {"error": f"Stock insuficiente (disponible: {prod['stock']} {prod['unit']})"},
                    "400 Bad Request",
                )
            conn.execute(
                f"INSERT INTO movements (product_id, kind, qty, reason, note, actor, unit_price, created_at) "
                f"VALUES (?, ?, ?, ?, ?, ?, ?, {NOW_LIMA})",
                (pid, kind, qty, reason, note, user["username"], unit_price),
            )
        return json_response(start_response, {"ok": True})

    if path == "/api/bobinas" and method == "POST":
        data = read_json(environ)
        measure = (data.get("measure") or "").strip()[:40]
        note = (data.get("note") or "").strip()[:200]
        pid = to_int(data.get("product_id")) or None
        if not pid:
            return json_response(start_response, {"error": "Elige la medida / producto"}, "400 Bad Request")
        raw = data.get("weights")
        if not isinstance(raw, list):
            raw = [data.get("weight")]
        if len(raw) > 200:
            return json_response(start_response, {"error": "Máximo 200 bobinas por vez"}, "400 Bad Request")
        weights = [round(to_float(w), 2) for w in raw]
        if not weights or any(w <= 0 or w > 100000 for w in weights):
            return json_response(start_response, {"error": "Revisa los pesos: deben ser números mayores a 0"}, "400 Bad Request")
        with get_db() as conn:
            if pid:
                prod = conn.execute("SELECT measure, name FROM products WHERE id = ?", (pid,)).fetchone()
                if not prod:
                    return json_response(start_response, {"error": "Ese producto ya no existe"}, "404 Not Found")
                measure = f"{prod['measure']} {prod['name']}".strip()[:60]
            for w in weights:
                conn.execute(
                    f"INSERT INTO bobinas (measure, product_id, weight, note, actor, created_at) VALUES (?, ?, ?, ?, ?, {NOW_LIMA})",
                    (measure, pid, w, note, user["username"]),
                )
        return json_response(start_response, {"ok": True, "count": len(weights)})

    if path == "/api/bobinas/status" and method == "POST":
        data = read_json(environ)
        bid, status = to_int(data.get("id")), data.get("status")
        if status not in ("pendiente", "buena", "mala"):
            return json_response(start_response, {"error": "Estado no válido"}, "400 Bad Request")
        if status == "pendiente" and user["role"] != "admin":
            return json_response(start_response, {"error": "Solo el administrador puede volver una bobina a pendiente"}, "403 Forbidden")
        with get_db() as conn:
            if status == "pendiente":
                cur = conn.execute("UPDATE bobinas SET status = 'pendiente', checked_by = '', checked_at = '' WHERE id = ? AND voided = 0", (bid,))
            else:
                cur = conn.execute(
                    f"UPDATE bobinas SET status = ?, checked_by = ?, checked_at = {NOW_LIMA} WHERE id = ? AND voided = 0",
                    (status, user["username"], bid),
                )
            if cur.rowcount == 0:
                return json_response(start_response, {"error": "La bobina no existe o fue anulada"}, "400 Bad Request")
        return json_response(start_response, {"ok": True})

    if path == "/api/bobinas/assign" and method == "POST":
        data = read_json(environ)
        pid = to_int(data.get("product_id"))
        raw_ids = data.get("ids") if isinstance(data.get("ids"), list) else []
        ids = [to_int(i) for i in raw_ids][:500]
        if not pid or not ids:
            return json_response(start_response, {"error": "Elige la medida y las bobinas"}, "400 Bad Request")
        with get_db() as conn:
            prod = conn.execute("SELECT measure, name FROM products WHERE id = ?", (pid,)).fetchone()
            if not prod:
                return json_response(start_response, {"error": "Ese producto ya no existe"}, "404 Not Found")
            measure = f"{prod['measure']} {prod['name']}".strip()[:60]
            for i in ids:
                conn.execute("UPDATE bobinas SET product_id = ?, measure = ? WHERE id = ? AND voided = 0", (pid, measure, i))
        return json_response(start_response, {"ok": True})

    if path == "/api/bobinas/void" and method == "POST":
        if user["role"] != "admin":
            return json_response(start_response, {"error": "Solo el administrador puede anular bobinas"}, "403 Forbidden")
        bid = to_int(read_json(environ).get("id"))
        with get_db() as conn:
            cur = conn.execute(
                f"UPDATE bobinas SET voided = 1, voided_by = ?, voided_at = {NOW_LIMA} WHERE id = ? AND voided = 0",
                (user["username"], bid),
            )
            if cur.rowcount == 0:
                return json_response(start_response, {"error": "La bobina no existe o ya fue anulada"}, "400 Bad Request")
        return json_response(start_response, {"ok": True})

    if path == "/api/export/bobinas.csv" and method == "GET":
        with get_db() as conn:
            rows = conn.execute("SELECT created_at, measure, weight, note, actor, voided, status, checked_by FROM bobinas ORDER BY id DESC").fetchall()
        return csv_response(
            start_response,
            "bobinas_demo.csv",
            ["Fecha", "Medida", "Peso_kg", "Nota", "Usuario", "Estado", "Verificacion", "Verificada_por"],
            [[r["created_at"], r["measure"], fmt_money(r["weight"]), r["note"], r["actor"], "ANULADA" if r["voided"] else "", (r["status"] or "pendiente").capitalize(), r["checked_by"]] for r in rows],
        )

    if path == "/api/movements/void" and method == "POST":
        if user["role"] != "admin":
            return json_response(start_response, {"error": "Solo el administrador puede anular movimientos"}, "403 Forbidden")
        mid = to_int(read_json(environ).get("id"))
        with get_db() as conn:
            mov = conn.execute("SELECT product_id, kind, qty FROM movements WHERE id = ? AND voided = 0", (mid,)).fetchone()
            if not mov:
                return json_response(start_response, {"error": "El movimiento no existe o ya fue anulado"}, "400 Bad Request")
            delta = -mov["qty"] if mov["kind"] == "ENTRADA" else mov["qty"]
            cur = conn.execute(
                f"UPDATE products SET stock = stock + ?, updated_at = {NOW_LIMA} WHERE id = ? AND stock + ? >= 0",
                (delta, mov["product_id"], delta),
            )
            if cur.rowcount == 0:
                return json_response(start_response, {"error": "No se puede anular: el stock quedaría negativo (ya se vendió o usó esa mercadería)"}, "400 Bad Request")
            conn.execute(
                f"UPDATE movements SET voided = 1, voided_by = ?, voided_at = {NOW_LIMA} WHERE id = ?",
                (user["username"], mid),
            )
        return json_response(start_response, {"ok": True})

    if path == "/api/password" and method == "POST":
        data = read_json(environ)
        old, new = data.get("old_password") or "", data.get("new_password") or ""
        if len(new) < 8:
            return json_response(start_response, {"error": "La nueva contraseña debe tener mínimo 8 caracteres"}, "400 Bad Request")
        with get_db() as conn:
            row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user["id"],)).fetchone()
            if not row or not verify_pw(old, row["password_hash"]):
                return json_response(start_response, {"error": "La contraseña actual no es correcta"}, "400 Bad Request")
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_pw(new), user["id"]))
        return json_response(start_response, {"ok": True})

    if path == "/api/users/update" and method == "POST":
        if user["role"] != "admin":
            return json_response(start_response, {"error": "Solo el administrador puede gestionar usuarios"}, "403 Forbidden")
        data = read_json(environ)
        uid, action = to_int(data.get("id")), data.get("action")
        with get_db() as conn:
            target = conn.execute("SELECT id, role, active FROM users WHERE id = ?", (uid,)).fetchone()
            if not target:
                return json_response(start_response, {"error": "Usuario no encontrado"}, "404 Not Found")
            if action == "reset":
                new = data.get("new_password") or ""
                if len(new) < 8:
                    return json_response(start_response, {"error": "La contraseña debe tener mínimo 8 caracteres"}, "400 Bad Request")
                conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_pw(new), uid))
            elif action == "toggle":
                if uid == user["id"]:
                    return json_response(start_response, {"error": "No puedes desactivar tu propia cuenta"}, "400 Bad Request")
                new_active = 0 if target["active"] else 1
                if new_active == 0 and target["role"] == "admin":
                    others = conn.execute("SELECT COUNT(*) AS n FROM users WHERE role = 'admin' AND active = 1 AND id != ?", (uid,)).fetchone()["n"]
                    if others == 0:
                        return json_response(start_response, {"error": "Debe quedar al menos un administrador activo"}, "400 Bad Request")
                conn.execute("UPDATE users SET active = ? WHERE id = ?", (new_active, uid))
                if new_active == 0:
                    for tok in [t for t, v in SESSIONS.items() if v["user_id"] == uid]:
                        SESSIONS.pop(tok, None)
            else:
                return json_response(start_response, {"error": "Acción no válida"}, "400 Bad Request")
        return json_response(start_response, {"ok": True})

    if path == "/api/users" and method == "POST":
        if user["role"] != "admin":
            return json_response(start_response, {"error": "Solo el administrador puede crear usuarios"}, "403 Forbidden")
        data = read_json(environ)
        u, p = (data.get("username") or "").strip(), data.get("password") or ""
        role = data.get("role") if data.get("role") in ("admin", "operador") else "operador"
        if len(u) < 2 or len(p) < 8:
            return json_response(start_response, {"error": "Usuario (mín. 2) y contraseña (mín. 8) requeridos"}, "400 Bad Request")
        with get_db() as conn:
            try:
                conn.execute("INSERT INTO users (username, password_hash, role) VALUES (?, ?, ?)", (u, hash_pw(p), role))
            except sqlite3.IntegrityError:
                return json_response(start_response, {"error": "Ese usuario ya existe"}, "400 Bad Request")
        return json_response(start_response, {"ok": True})

    return json_response(start_response, {"error": "Ruta no encontrada"}, "404 Not Found")


def application(environ, start_response):
    try:
        return _application(environ, start_response)
    except Exception as e:
        print("ERROR:", repr(e))
        return json_response(start_response, {"error": "Error interno del servidor"}, "500 Internal Server Error")


if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", "8000"))
    host = "0.0.0.0" if PERMITIR_OTRAS_PCS else "127.0.0.1"
    url = f"http://localhost:{port}"
    if puerto_ocupado(port):
        print("El sistema ya está abierto. Abriendo el navegador...")
        if ABRIR_NAVEGADOR:
            webbrowser.open(url)
        raise SystemExit
    HTTPD = make_server(host, port, application)
    threading.Thread(target=respaldo_periodico, daemon=True).start()
    print(f"Fábrica Demo — Planilla en {url} (Ctrl+C para detener)")
    print("Respaldo automático activado (carpeta 'respaldos').")
    if ABRIR_NAVEGADOR:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        HTTPD.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        HTTPD.server_close()
    print("Sistema apagado.")