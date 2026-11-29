"""Asystent — backend. FastAPI serwuje SPA (/) i REST API (/api/*).
Uruchom:  uvicorn server:app --reload
"""
import os
import io
import sys
import shutil
import sqlite3
import zipfile
import re
import json
import time
import base64
import uuid
import urllib.request
import urllib.error
import urllib.parse
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from datetime import date
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from db import init_db, get_conn, rows, DATA_DIR, DB_PATH

app = FastAPI(title="Asystent")
init_db()

# pliki aplikacji (w .exe rozpakowane do sys._MEIPASS), dane użytkownika w DATA_DIR
APP_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
UPLOAD_DIR = DATA_DIR / "uploads"   # względem bieżącego katalogu danych (w wersji webowej — konta)


@app.get("/uploads/{name}")
def serve_upload(name: str):
    f = UPLOAD_DIR / os.path.basename(name)
    if not f.exists() and not sync.fetch_file(name):   # plik z innego urządzenia: dociągnij z konta
        raise HTTPException(404, "Nie ma takiego pliku.")
    return FileResponse(f.path())


@app.get("/")
def home():
    return FileResponse(APP_DIR / "index.html")


@app.get("/logo.png")
def logo():
    return FileResponse(APP_DIR / "logo.png")


@app.get("/icon-{size}.png")
def app_icon(size: int):
    if size not in (192, 512):
        raise HTTPException(404)
    return FileResponse(APP_DIR / f"icon-{size}.png")


@app.get("/manifest.webmanifest")
def manifest():
    """Instalacja na telefonie („Dodaj do ekranu głównego”)."""
    return Response(json.dumps({
        "name": "Asystent studenta", "short_name": "Asystent", "lang": "pl",
        "start_url": "./", "scope": "./", "display": "standalone",
        "background_color": "#0b0b14", "theme_color": "#0b0b14",
        "icons": [{"src": "icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
                  {"src": "icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}],
    }, ensure_ascii=False), media_type="application/manifest+json")


# ---------- modele wejściowe ----------
class Task(BaseModel):
    title: str
    date: str
    start_time: str | None = None
    end_time: str | None = None
    priority: str = "normal"
    notes: str = ""
    remind_at: str | None = None
    kind: str = ""
    note_id: int | None = None
    room: str = ""
    building: str = ""


class TaskPatch(BaseModel):
    title: str | None = None
    date: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    priority: str | None = None
    notes: str | None = None
    remind_at: str | None = None
    done: bool | None = None
    kind: str | None = None
    note_id: int | None = None
    room: str | None = None
    building: str | None = None


class Source(BaseModel):
    name: str
    kind: str = "other"
    expected: float = 0
    note: str = ""


class Transaction(BaseModel):
    type: str            # income | expense
    amount: float
    category: str = ""
    source_id: int | None = None
    date: str
    note: str = ""


# ---------- TASKS ----------
@app.get("/api/tasks")
def list_tasks(day: str | None = None, month: str | None = None):
    # dołącz tytuł powiązanej notatki (np. kolokwium → notatka do powtórki)
    q = ("SELECT t.*, n.title note_title, n.notebook_id note_nb FROM tasks t "
         "LEFT JOIN notes n ON n.id=t.note_id ")
    order = " ORDER BY t.date, t.start_time IS NULL, t.start_time"
    with get_conn() as c:
        if day:
            cur = c.execute(q + "WHERE t.date=?" + order, (day,))
        elif month:  # YYYY-MM — widok kalendarza
            cur = c.execute(q + "WHERE t.date LIKE ?" + order, (month + "%",))
        else:
            cur = c.execute(q + order)
        return rows(cur)


@app.get("/api/tasks/next-day")
def next_day(after: str):
    """Najbliższy dzień po `after`, w którym coś jest w kalendarzu (do subtelnej zapowiedzi na pulpicie)."""
    with get_conn() as c:
        r = c.execute("SELECT MIN(date) d FROM tasks WHERE date>?", (after,)).fetchone()
    return {"date": r["d"], "tasks": list_tasks(day=r["d"])} if r["d"] else {}


TASK_KEY = ("title", "date", "start_time", "end_time", "room", "building")


def dedupe_tasks(c) -> int:
    """Identyczne wpisy w planie (ten sam tytuł, dzień, godziny i sala) — zostaje jeden. Dublowały się np. przy podwójnym
    kliknięciu „Dodaj” albo synchronizacji dwóch urządzeń. Zostaje wpis z najmniejszym uid, więc każde urządzenie wybiera ten sam."""
    cols = {r[1] for r in c.execute("PRAGMA table_info(tasks)")}
    key = [k for k in TASK_KEY if k in cols]
    if "uid" not in cols:
        return 0
    expr = ",".join(f"COALESCE({k},'')" for k in key)
    groups = c.execute(f"SELECT {expr}, COUNT(*) n FROM tasks GROUP BY {expr} HAVING n>1").fetchall()
    removed = 0
    todo_cols = {r[1] for r in c.execute("PRAGMA table_info(todo_items)")} if c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='todo_items'").fetchone() else set()
    for g in groups:
        where = " AND ".join(f"COALESCE({k},'')=?" for k in key)
        ids = c.execute(f"SELECT id FROM tasks WHERE {where} ORDER BY uid IS NULL, uid, id", tuple(g[:len(key)])).fetchall()
        keep, drop = ids[0][0], [r[0] for r in ids[1:]]
        for d in drop:
            for col in ("anchor_id", "task_id"):
                if col in todo_cols:
                    c.execute(f"UPDATE todo_items SET {col}=? WHERE {col}=?", (keep, d))
            # notatka / przypomnienie z duplikatu przechodzą na wpis, który zostaje
            c.execute("UPDATE tasks SET note_id=COALESCE(note_id,(SELECT note_id FROM tasks WHERE id=?)), "
                      "notes=CASE WHEN COALESCE(notes,'')='' THEN (SELECT notes FROM tasks WHERE id=?) ELSE notes END WHERE id=?", (d, d, keep))
            c.execute("DELETE FROM tasks WHERE id=?", (d,))
            removed += 1
    return removed


@app.post("/api/tasks")
def add_task(t: Task):
    with get_conn() as c:
        same = c.execute("SELECT id FROM tasks WHERE title=? AND date=? AND COALESCE(start_time,'')=COALESCE(?,'') "
                         "AND COALESCE(end_time,'')=COALESCE(?,'') AND COALESCE(room,'')=COALESCE(?,'') AND COALESCE(building,'')=COALESCE(?,'')",
                         (t.title, t.date, t.start_time, t.end_time, t.room, t.building)).fetchone()
        if same:   # podwójne kliknięcie „Dodaj” albo ten sam wpis drugi raz — bez dubla w planie
            return {"id": same[0]}
        cur = c.execute(
            "INSERT INTO tasks(title,date,start_time,end_time,priority,notes,remind_at,kind,note_id,room,building) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (t.title, t.date, t.start_time, t.end_time, t.priority, t.notes, t.remind_at, t.kind, t.note_id, t.room, t.building))
        return {"id": cur.lastrowid}


@app.patch("/api/tasks/{tid}")
def patch_task(tid: int, p: TaskPatch):
    # exclude_unset: jawne null czyści pole (np. odpięcie notatki, usunięcie godziny)
    fields = p.model_dump(exclude_unset=True)
    for k in ("title", "date", "done"):
        if fields.get(k, 0) is None:
            del fields[k]
    if not fields:
        return {"updated": 0}
    if "done" in fields:
        fields["done"] = int(fields["done"])
    sets = ", ".join(f"{k}=?" for k in fields)
    with get_conn() as c:
        c.execute(f"UPDATE tasks SET {sets} WHERE id=?", (*fields.values(), tid))
    return {"updated": 1}


@app.delete("/api/tasks/{tid}")
def del_task(tid: int):
    with get_conn() as c:
        c.execute("DELETE FROM tasks WHERE id=?", (tid,))
    return {"deleted": 1}


# ---------- SOURCES ----------
@app.get("/api/sources")
def list_sources():
    with get_conn() as c:
        return rows(c.execute("SELECT * FROM sources ORDER BY name"))


@app.post("/api/sources")
def add_source(s: Source):
    with get_conn() as c:
        cur = c.execute("INSERT INTO sources(name,kind,expected,note) VALUES(?,?,?,?)",
                        (s.name, s.kind, s.expected, s.note))
        return {"id": cur.lastrowid}


@app.delete("/api/sources/{sid}")
def del_source(sid: int):
    with get_conn() as c:
        c.execute("DELETE FROM sources WHERE id=?", (sid,))
    return {"deleted": 1}


# ---------- TRANSACTIONS ----------
@app.get("/api/transactions")
def list_tx(month: str | None = None):
    with get_conn() as c:
        if month:  # YYYY-MM
            cur = c.execute("SELECT * FROM transactions WHERE date LIKE ? ORDER BY date DESC, id DESC", (month + "%",))
        else:
            cur = c.execute("SELECT * FROM transactions ORDER BY date DESC, id DESC")
        return rows(cur)


@app.post("/api/transactions")
def add_tx(t: Transaction):
    if t.type not in ("income", "expense"):
        raise HTTPException(400, "type musi być income|expense")
    with get_conn() as c:
        cur = c.execute(
            "INSERT INTO transactions(type,amount,category,source_id,date,note) VALUES(?,?,?,?,?,?)",
            (t.type, abs(t.amount), t.category, t.source_id, t.date, t.note))
        return {"id": cur.lastrowid}


@app.delete("/api/transactions/{tid}")
def del_tx(tid: int):
    with get_conn() as c:
        c.execute("DELETE FROM transactions WHERE id=?", (tid,))
    return {"deleted": 1}


# ---------- NAUKA: notebooks & notes ----------
class Notebook(BaseModel):
    name: str
    color: str = "#8b7cff"
    purpose: str = ""
    description: str = ""
    teacher: str = ""        # skrót do wyświetlania (starsze wersje aplikacji czytają tylko to pole)
    teachers: str = ""       # JSON: [{"role": "Wykład", "name": "dr …", "email": "…"}]
    email: str = ""
    room: str = ""
    theme: str = "midnight"


class NotebookPatch(BaseModel):
    name: str | None = None
    color: str | None = None
    purpose: str | None = None
    description: str | None = None
    teacher: str | None = None
    teachers: str | None = None
    email: str | None = None
    room: str | None = None
    theme: str | None = None


class NoteCreate(BaseModel):
    notebook_id: int
    title: str = "Nowa notatka"
    purpose: str = ""
    description: str = ""


class NotePatch(BaseModel):
    title: str | None = None
    purpose: str | None = None
    description: str | None = None
    content: Any | None = None      # lista bloków (JSON)


@app.get("/api/notebooks")
def list_notebooks():
    with get_conn() as c:
        nbs = rows(c.execute("SELECT * FROM notebooks ORDER BY created_at"))
        counts = {r["notebook_id"]: r["n"] for r in
                  c.execute("SELECT notebook_id, COUNT(*) n FROM notes GROUP BY notebook_id")}
        last = {r["notebook_id"]: r["m"] for r in
                c.execute("SELECT notebook_id, MAX(updated_at) m FROM notes GROUP BY notebook_id")}
        exams = {r["notebook_id"]: r["n"] for r in   # notatki na kolokwium / zaliczenie / egzamin / sesję
                 c.execute("SELECT notebook_id, COUNT(*) n FROM notes WHERE lower(purpose) IN "
                           "('kolokwium','egzamin','zaliczenie','sesja') GROUP BY notebook_id")}
    for nb in nbs:
        nb["notes"] = counts.get(nb["id"], 0)
        nb["exams"] = exams.get(nb["id"], 0)
        nb["last_edit"] = last.get(nb["id"]) or nb.get("created_at")
    return nbs


@app.post("/api/notebooks")
def add_notebook(nb: Notebook):
    with get_conn() as c:
        cur = c.execute(
            "INSERT INTO notebooks(name,color,purpose,description,teacher,teachers,email,room,theme) VALUES(?,?,?,?,?,?,?,?,?)",
            (nb.name, nb.color, nb.purpose, nb.description, nb.teacher, nb.teachers, nb.email, nb.room, nb.theme))
        return {"id": cur.lastrowid}


@app.patch("/api/notebooks/{nid}")
def patch_notebook(nid: int, p: NotebookPatch):
    fields = {k: v for k, v in p.model_dump().items() if v is not None}
    if not fields:
        return {"updated": 0}
    sets = ", ".join(f"{k}=?" for k in fields)
    with get_conn() as c:
        c.execute(f"UPDATE notebooks SET {sets} WHERE id=?", (*fields.values(), nid))
    return {"updated": 1}


@app.delete("/api/notebooks/{nid}")
def del_notebook(nid: int):
    with get_conn() as c:
        c.execute("DELETE FROM notebooks WHERE id=?", (nid,))
    return {"deleted": 1}


@app.get("/api/notes/all")
def list_all_notes():
    with get_conn() as c:
        return rows(c.execute("SELECT id,notebook_id,title,updated_at FROM notes ORDER BY updated_at DESC"))


@app.get("/api/notes")
def list_notes(notebook_id: int):
    with get_conn() as c:
        return rows(c.execute(
            "SELECT id,notebook_id,title,purpose,description,group_id,created_at,updated_at FROM notes WHERE notebook_id=? ORDER BY updated_at DESC",
            (notebook_id,)))


# ---------- NAUKA: grupy notatek ----------
class NoteGroup(BaseModel):
    notebook_id: int
    name: str


class NoteGroupPatch(BaseModel):
    name: str | None = None


class NoteAssign(BaseModel):
    group_id: int | None = None      # None = wyjmij z grupy


@app.get("/api/note-groups")
def list_note_groups(notebook_id: int):
    with get_conn() as c:
        return rows(c.execute(
            "SELECT id,notebook_id,name,position,created_at FROM note_groups WHERE notebook_id=? ORDER BY position, id",
            (notebook_id,)))


@app.post("/api/note-groups")
def add_note_group(g: NoteGroup):
    with get_conn() as c:
        pos = c.execute("SELECT COALESCE(MAX(position),0)+1 p FROM note_groups WHERE notebook_id=?",
                        (g.notebook_id,)).fetchone()["p"]
        cur = c.execute("INSERT INTO note_groups(notebook_id,name,position) VALUES(?,?,?)",
                        (g.notebook_id, g.name, pos))
        return {"id": cur.lastrowid}


@app.patch("/api/note-groups/{gid}")
def patch_note_group(gid: int, p: NoteGroupPatch):
    if p.name is None:
        return {"updated": 0}
    with get_conn() as c:
        c.execute("UPDATE note_groups SET name=? WHERE id=?", (p.name, gid))
    return {"updated": 1}


@app.delete("/api/note-groups/{gid}")
def del_note_group(gid: int):
    with get_conn() as c:
        c.execute("UPDATE notes SET group_id=NULL WHERE group_id=?", (gid,))
        c.execute("DELETE FROM note_groups WHERE id=?", (gid,))
    return {"deleted": 1}


@app.patch("/api/notes/{nid}/group")
def assign_note_group(nid: int, a: NoteAssign):
    with get_conn() as c:
        c.execute("UPDATE notes SET group_id=? WHERE id=?", (a.group_id, nid))
    return {"updated": 1}


@app.post("/api/notes")
def add_note(n: NoteCreate):
    with get_conn() as c:
        cur = c.execute(
            "INSERT INTO notes(notebook_id,title,purpose,description,created_at,updated_at) VALUES(?,?,?,?,datetime('now'),datetime('now'))",
            (n.notebook_id, n.title, n.purpose, n.description))
        return {"id": cur.lastrowid}


@app.get("/api/notes/{nid}")
def get_note(nid: int):
    with get_conn() as c:
        r = c.execute("SELECT * FROM notes WHERE id=?", (nid,)).fetchone()
    if not r:
        raise HTTPException(404, "nie ma notatki")
    d = dict(r)
    d["content"] = json.loads(d.get("content") or "[]")
    return d


@app.patch("/api/notes/{nid}")
def patch_note(nid: int, p: NotePatch):
    sets, vals = [], []
    if p.title is not None:
        sets.append("title=?"); vals.append(p.title)
    if p.purpose is not None:
        sets.append("purpose=?"); vals.append(p.purpose)
    if p.description is not None:
        sets.append("description=?"); vals.append(p.description)
    if p.content is not None:
        sets.append("content=?"); vals.append(json.dumps(p.content, ensure_ascii=False))
    if not sets:
        return {"updated": 0}
    sets.append("updated_at=datetime('now')")
    with get_conn() as c:
        c.execute(f"UPDATE notes SET {', '.join(sets)} WHERE id=?", (*vals, nid))
    return {"updated": 1}


@app.delete("/api/notes/{nid}")
def del_note(nid: int):
    with get_conn() as c:
        c.execute("DELETE FROM notes WHERE id=?", (nid,))
    return {"deleted": 1}


# ---------- UPLOAD plików (PDF itp.) ----------
class Upload(BaseModel):
    filename: str
    data: str            # base64 (może mieć prefiks data:...;base64,)


@app.post("/api/upload")
def upload_file(u: Upload):
    raw = u.data
    if "," in raw and raw.strip().startswith("data:"):
        raw = raw.split(",", 1)[1]
    try:
        blob = base64.b64decode(raw)
    except Exception:
        raise HTTPException(400, "Niepoprawne dane pliku.")
    if len(blob) > 40 * 1024 * 1024:
        raise HTTPException(413, "Plik za duży (max 40 MB).")
    ext = os.path.splitext(u.filename)[1].lower()
    if ext not in (".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp"):
        raise HTTPException(400, "Dozwolone: PDF lub obraz.")
    safe = re.sub(r"[^a-zA-Z0-9._-]", "_", os.path.basename(u.filename))[:60] or ("plik" + ext)
    name = uuid.uuid4().hex[:10] + "_" + safe
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    (UPLOAD_DIR / name).write_bytes(blob)
    sync.push_file_soon(name)   # od razu na konto: inne urządzenia otworzą plik bez czekania na synchronizację
    return {"url": "uploads/" + name, "name": u.filename}   # względny: działa pod / i pod /asystent/app/


# ---------- AI: notatka z Gemini 2.0 Flash ----------
class AINote(BaseModel):
    text: str
    topic: str = ""
    instructions: str = ""
    style: str = ""


def _norm_key(k: str) -> str:
    # usuń otaczające cudzysłowy i wszystkie białe znaki (wklejony klucz bywa łamany na linie / ze spacją)
    return "".join(k.strip().strip('"').strip("'").split())


def _gemini_key() -> str | None:
    k = os.getenv("GEMINI_API_KEY")
    if k:
        return _norm_key(k)
    for p in (DATA_DIR / ".gemini_key", APP_DIR / ".gemini_key"):
        if p.exists():
            return _norm_key(p.read_text(encoding="utf-8"))
    return None


def _clean_ai_html(s: str) -> str:
    s = s.strip()
    # usuń ewentualne ```html ... ``` opakowanie
    s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
    s = re.sub(r"\s*```$", "", s)
    # bez własnego tła/ramki: usuń atrybuty style/class i zamień blockquote na zwykły akapit
    s = re.sub(r'\s(style|class)="[^"]*"', "", s)
    s = re.sub(r"</?blockquote>", lambda m: "<p>" if "/" not in m.group(0) else "</p>", s)
    s = _fix_foreign(s)
    return s.strip()


_CYR = re.compile(r"[\u0400-\u04FF]+(?:[-'][\u0400-\u04FF]+)*")
_TRANSLIT = dict(zip("абвгґдеєжзиіїйклмнопрстуфхцчшщьюяыэёъ",
                     ["a", "b", "w", "g", "g", "d", "e", "je", "ż", "z", "y", "i", "ji", "j", "k", "l", "m", "n", "o", "p", "r", "s", "t",
                      "u", "f", "ch", "c", "cz", "sz", "szcz", "", "ju", "ja", "y", "e", "jo", ""]))


def _fix_foreign(s: str) -> str:
    """Gemini czasem wtrąci słowo cyrylicą (np. „формулює” zamiast „formułuje”). Takie słowa poprawiamy krótkim
    zapytaniem (tylko te słowa z kontekstem), a gdy się nie uda — transliterujemy na alfabet łaciński."""
    words = list(dict.fromkeys(m.group(0) for m in _CYR.finditer(s)))[:40]
    if not words:
        return s
    fix = {}
    try:
        text = re.sub(r"<[^>]+>", " ", s)
        ctx = []
        for w in words:
            i = text.find(w)
            ctx.append({"slowo": w, "kontekst": re.sub(r"\s+", " ", text[max(0, i - 120): i + len(w) + 120]).strip()})
        out = gemini([{"text": "W polskiej notatce do nauki pojawiły się słowa zapisane cyrylicą lub w innym języku. Dla każdego podaj "
                               "poprawne polskie słowo albo wyrażenie pasujące gramatycznie do kontekstu. Odpowiedz WYŁĄCZNIE obiektem JSON "
                               "{\"słowo obce\": \"polski odpowiednik\"}.\n" + json.dumps(ctx, ensure_ascii=False)}],
                     max_tokens=1024, temperature=0.1, timeout=40, tries=2, kind="fix", json_mode=True)
        fix = {k: v for k, v in json.loads(out).items() if isinstance(v, str) and not _CYR.search(v)}
    except Exception:
        fix = {}

    def tr(w: str) -> str:
        r = "".join(_TRANSLIT.get(ch.lower(), ch) if ch.lower() in _TRANSLIT else ch for ch in w)
        return r[:1].upper() + r[1:] if w[:1].isupper() else r
    return _CYR.sub(lambda m: fix.get(m.group(0)) or tr(m.group(0)), s)


class GeminiError(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status, self.msg = status, msg


# ---------- zużycie AI (liczone lokalnie: Google nie udostępnia stanu limitu przez klucz) ----------
USAGE = DATA_DIR / "ai_usage.json"
_usage_lock = threading.Lock()
_recent: list = []   # (czas, tokeny wejściowe, model) z ostatniej minuty — do RPM/TPM
# Limity Gemini są liczone na PROJEKT Google Cloud (wszystkie klucze z jednego projektu dzielą pulę) i OSOBNO dla każdego
# modelu: zapytania/min (RPM), tokeny wejściowe/min (TPM), zapytania/dzień (RPD, odnowienie o północy czasu pacyficznego).
# Wartości darmowego planu wg AI Studio → Rate limits; prawdziwe liczby aplikacja odczytuje z odpowiedzi 429 (quotaValue).
FREE_LIMITS = {
    "gemini-3.6-flash": {"rpm": 5, "tpm": 250_000, "rpd": 20},
}
GUESS_LIMITS = {"lite": {"rpm": 15, "tpm": 250_000, "rpd": 1000}, "flash": {"rpm": 10, "tpm": 250_000, "rpd": 250}}


def _limits_for(model: str, u: dict | None = None) -> dict:
    """Limity modelu: odczytane z odpowiedzi Google > tabela darmowego planu > szacunek dla rodziny (lite / flash)."""
    u = _usage_load() if u is None else u
    base = dict(FREE_LIMITS.get(model) or GUESS_LIMITS["lite" if "lite" in model else "flash"])
    seen = (u.get("limits_seen") or {}).get(model) or {}
    base.update({k: v for k, v in seen.items() if k in ("rpm", "tpm", "rpd")})
    base["source"] = "google" if seen else ("tabela" if model in FREE_LIMITS else "szacunek")
    return base


def _learn_limits(model: str, detail: str):
    """Z odpowiedzi 429 (QuotaFailure) zapamiętaj prawdziwy limit dla modelu i tego projektu."""
    try:
        errs = json.loads(detail).get("error", {}).get("details", [])
    except Exception:
        return
    got = {}
    for dd in errs:
        for v in dd.get("violations", []) or []:
            qid, val = v.get("quotaId", ""), v.get("quotaValue")
            mdl = (v.get("quotaDimensions") or {}).get("model") or model
            if not val or mdl != model:
                continue
            key = "rpd" if "PerDay" in qid else ("tpm" if "Token" in qid or "token" in v.get("quotaMetric", "") else "rpm")
            got[key] = int(val)
    if got:
        with _usage_lock:
            u = _usage_load()
            u.setdefault("limits_seen", {}).setdefault(model, {}).update(got)
            USAGE.write_text(json.dumps(u), encoding="utf-8")


def _pacific_now() -> datetime:
    """Darmowe limity Gemini odnawiają się o północy czasu pacyficznego."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Los_Angeles"))
    except Exception:   # brak bazy stref (np. Windows bez tzdata) — przybliżenie DST USA
        u = datetime.now(timezone.utc)
        off = -7 if 3 <= u.month <= 10 else -8
        return u.astimezone(timezone(timedelta(hours=off)))


def _usage_load() -> dict:
    try:
        return json.loads(USAGE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _usage_add(kind: str, meta: dict | None = None, ok: bool = True, daily_limit: bool = False, model: str = ""):
    with _usage_lock:
        u = _usage_load()
        days = u.setdefault("days", {})
        d = days.setdefault(_pacific_now().date().isoformat(), {"req": 0, "in": 0, "out": 0, "err": 0, "kinds": {}})
        d["req"] += 1
        d["kinds"][kind] = d["kinds"].get(kind, 0) + 1
        if not ok:
            d["err"] += 1
        if daily_limit:
            d["limit_hit"] = True
        if model:   # każdy model ma osobny limit — licznik na model
            m = d.setdefault("models", {}).setdefault(model, {"req": 0, "in": 0, "out": 0})
            m["req"] += 1
            if meta:
                m["in"] += int(meta.get("promptTokenCount") or 0)
                m["out"] += int(meta.get("candidatesTokenCount") or 0) + int(meta.get("thoughtsTokenCount") or 0)
            if daily_limit:
                m["limit_hit"] = True
        now = time.time()
        _recent.append((now, int((meta or {}).get("promptTokenCount") or 0), model))
        _recent[:] = [r for r in _recent if now - r[0] < 60]
        if meta:
            d["in"] += int(meta.get("promptTokenCount") or 0)
            d["out"] += int(meta.get("candidatesTokenCount") or 0) + int(meta.get("thoughtsTokenCount") or 0)
        for k in sorted(days)[:-60]:          # trzymamy ostatnie 60 dni
            days.pop(k)
        USAGE.write_text(json.dumps(u), encoding="utf-8")


_models_cache: dict = {"at": 0.0, "list": []}
_last_model = {"name": ""}


def _discover_models(key: str, base: str) -> list[str]:
    """Modele „flash” dostępne dla klucza (z listy Google, odświeżanej co 6 h) — od najnowszego, „lite” na końcu."""
    if time.time() - _models_cache["at"] < 6 * 3600:
        return _models_cache["list"]
    names = []
    try:
        req = urllib.request.Request(base + "/v1beta/models?pageSize=200", headers={"x-goog-api-key": key})
        with urllib.request.urlopen(req, timeout=10) as r:
            for m in json.loads(r.read().decode("utf-8")).get("models", []):
                n = m.get("name", "").removeprefix("models/")
                if ("generateContent" in m.get("supportedGenerationMethods", []) and re.match(r"gemini-[\d.]+-flash", n)
                        and not re.search(r"image|tts|live|audio|embed|exp|thinking", n)):
                    names.append(n)
    except Exception:
        pass
    ver = lambda n: tuple(int(x) for x in re.findall(r"\d+", n.split("-")[1]))
    names.sort(key=lambda n: ("lite" in n, "preview" in n, tuple(-v for v in ver(n)), len(n)))
    _models_cache.update(at=time.time(), list=names)
    return names


def _model_chain(key: str, base: str) -> list[str]:
    """Model główny + zapasowe: GEMINI_FALLBACK (lista po przecinku) albo automatycznie wykryte modele flash."""
    main = os.getenv("GEMINI_MODEL", "gemini-3.6-flash")
    env = os.getenv("GEMINI_FALLBACK")
    extra = [m.strip() for m in env.split(",") if m.strip()] if env is not None else _discover_models(key, base)
    chain = [main]
    for m in extra:
        if m not in chain:
            chain.append(m)
    return chain[:4]


def gemini(parts: list, max_tokens: int = 4096, temperature: float = 0.4, timeout: int = 90, tries: int = 3,
           kind: str = "other", json_mode: bool = False) -> str:
    """Jedno zapytanie generateContent (tekst/audio). Ponawia przy 503/429/zerwanym połączeniu, a gdy model
    nie odpowiada, jest przeciążony albo wyczerpał limit — przechodzi na kolejny model z łańcucha."""
    key = _gemini_key()
    if not key:
        raise GeminiError(400, "Brak klucza Gemini. Dodaj go w Ustawieniach (⚙ na dole paska menu).")
    body = json.dumps({
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens,
                             **({"responseMimeType": "application/json"} if json_mode else {})},
    }).encode("utf-8")
    base = os.getenv("GEMINI_API_BASE", "https://generativelanguage.googleapis.com")
    chain = _model_chain(key, base)
    err = None
    for mi, model in enumerate(chain):
        last = mi == len(chain) - 1
        url = base + "/v1beta/models/" + model + ":generateContent"
        data = None
        # przy zapasowym modelu pod ręką nie czekamy długo na przeciążony — jedna powtórka i dalej
        n = tries if last else min(tries, 2)
        for attempt in range(n):
            # klucz w nagłówku (nie w adresie): dowolne znaki, nie trafia do logów z adresami
            req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "x-goog-api-key": key}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    data = json.loads(r.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "replace")
                daily = "PerDay" in detail or "per day" in detail.lower()
                if e.code in (503, 429, 500) and attempt < n - 1 and not daily:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                if e.code == 429:   # odrzucone przez limit — liczy się do dziennego wykorzystania tego modelu
                    _learn_limits(model, detail)
                    _usage_add(kind, ok=False, daily_limit=daily and mi == 0, model=model)
                    if daily:
                        _usage_mark_hit(model)
                err = GeminiError(e.code, f"Gemini API błąd {e.code}: {detail[:300]}")
                break
            except Exception as e:
                if attempt < n - 1:
                    time.sleep(1)
                    continue
                err = GeminiError(502, f"Nie udało się połączyć z Gemini: {e}")
        if data is None:
            # zły klucz / złe zapytanie — inny model nic nie zmieni; 404 = model niedostępny → następny
            if err and err.status in (400, 401, 403) and "not found" not in err.msg.lower():
                raise err
            continue
        _usage_add(kind, data.get("usageMetadata"), model=model)
        cand = (data.get("candidates") or [{}])[0]
        # modele 3.x mogą zwrócić kilka części (w tym „myśli”) — sklejamy sam tekst odpowiedzi
        text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts") or [] if not p.get("thought"))
        if text:
            _last_model["name"] = model
            _last_model["finish"] = cand.get("finishReason") or ""
            return text
        if cand.get("finishReason") == "MAX_TOKENS":   # myślenie modelu zjadło cały limit tokenów odpowiedzi
            raise GeminiError(502, "Gemini nie zdążył odpowiedzieć — za mały limit tokenów odpowiedzi.")
        fb = (data.get("promptFeedback") or {}).get("blockReason") or cand.get("finishReason")
        raise GeminiError(502, f"Gemini nie zwrócił odpowiedzi{(' (' + fb + ')') if fb else ''}.")
    raise err or GeminiError(502, "Gemini nie odpowiada.")


def _instr_line(instructions: str) -> str:
    instructions = (instructions or "").strip()[:2000]
    return (f"WSKAZÓWKI STUDENTA (najważniejsze — dostosuj do nich zakres, układ i akcenty notatki): „{instructions}”\n"
            if instructions else "")


def _note_prompt(text: str, topic: str, fmt: str = "html", instructions: str = "", style: str = "") -> str:
    fmt_rule = ("Odpowiedz WYŁĄCZNIE treścią notatki w prostym HTML, używając tylko tagów: "
                "<h3>, <h4>, <p>, <ul>, <ol>, <li>, <strong>, <em>, <mark>. "
                "Nie używaj <blockquote>, nie dodawaj żadnych atrybutów style ani class. "
                "Nie dodawaj komentarzy, wstępu ani znaczników ```.\n" + READABLE_RULE + "\n") if fmt == "html" else (
               "Odpowiedz WYŁĄCZNIE treścią notatki w Markdown (nagłówki ###, listy -, **pogrubienia**). "
               "Bez wstępu i komentarzy.\n\n")
    topic = topic.strip()
    topic_line = (f"Temat przewodni podany przez studenta: „{topic}”. Trzymaj się go.\n"
                  if topic else
                  "Temat nie został podany — sam rozpoznaj główny temat na podstawie treści.\n")

    prompt = (
        "Jesteś doświadczonym korepetytorem akademickim. Zamień poniższą, podyktowaną i chaotyczną "
        "wypowiedź z wykładu w PEŁNĄ, uporządkowaną notatkę do nauki na studia.\n"
        + topic_line + _instr_line(instructions) +
        "Zasady:\n"
        "- Pisz po polsku, rzeczowo i zrozumiale dla studenta.\n"
        "- Popraw interpunkcję, literówki i gramatykę; usuń dygresje, wtrącenia i wulgaryzmy.\n"
        "- Zachowaj WSZYSTKIE fakty, daty, nazwiska, definicje i zależności przyczynowo-skutkowe.\n"
        "- Rozwiń skróty myślowe tak, aby notatka była kompletna i samodzielna do nauki.\n"
        "- Uporządkuj: krótki tytuł (nagłówek), wprowadzenie, sekcje tematyczne, listy punktowane, "
        "pogrubione kluczowe pojęcia, a na końcu sekcję „Najważniejsze do zapamiętania”.\n"
        "- Jeśli czegoś brakuje w wypowiedzi, nie zmyślaj faktów.\n"
        + _style_rule(style) + fmt_rule +
        "Treść do przetworzenia:\n" + text
    )

    return prompt


class NotePrompt(BaseModel):
    text: str
    topic: str = ""
    instructions: str = ""
    style: str = ""


@app.post("/api/ai/note/prompt")
def ai_note_prompt(a: NotePrompt):
    """Tryb bez klucza: gotowe polecenie do wklejenia w zwykły czat (Gemini/ChatGPT)."""
    if not a.text.strip():
        raise HTTPException(400, "Pusty tekst — nie ma z czego zrobić notatki.")
    return {"prompt": _note_prompt(a.text, a.topic, "markdown", a.instructions, a.style)}


# ---------- USTAWIENIA: połączenie z AI ----------
SETTINGS = DATA_DIR / "settings.json"


def _settings() -> dict:
    try:
        return json.loads(SETTINGS.read_text(encoding="utf-8"))
    except Exception:
        return {}


class AiSettings(BaseModel):
    key: str | None = None        # nowy klucz Gemini ("" = usuń)
    mode: str | None = None       # key | chat
    chat: str | None = None       # gemini | chatgpt


@app.get("/api/settings/ai")
def get_ai_settings():
    k = _gemini_key()
    st = _settings()
    return {"has_key": bool(k), "masked": (k[:4] + "…" + k[-4:]) if k and len(k) > 10 else ("•••" if k else ""),
            "from_env": bool(os.getenv("GEMINI_API_KEY")), "mode": st.get("mode", "key"), "chat": st.get("chat", "gemini")}


@app.post("/api/settings/ai")
def set_ai_settings(p: AiSettings):
    st = _settings()
    if p.mode in ("key", "chat"):
        st["mode"] = p.mode
    if p.chat in ("gemini", "chatgpt"):
        st["chat"] = p.chat
    SETTINGS.write_text(json.dumps(st), encoding="utf-8")
    kf = DATA_DIR / ".gemini_key"
    if p.key is not None:
        k = _norm_key(p.key)
        if not k:
            kf.unlink(missing_ok=True)
        else:
            # dowolny format (Google zmienia postać kluczy) — o poprawności decyduje test połączenia
            if len(k) < 8 or len(k) > 1000:
                raise HTTPException(400, "Klucz jest za krótki albo za długi — skopiuj go jeszcze raz z Google AI Studio.")
            kf.write_text(k, encoding="utf-8")
    return get_ai_settings()


@app.post("/api/settings/ai/test")
def test_ai():
    try:
        out = gemini([{"text": "Odpowiedz jednym słowem: OK"}], max_tokens=512, temperature=0, timeout=30, tries=1, kind="test")   # zapas na „myślenie” modeli 3.x
        return {"ok": True, "reply": out.strip()[:40], "model": _last_model["name"],
                "fallback": _last_model["name"] != os.getenv("GEMINI_MODEL", "gemini-3.6-flash")}
    except GeminiError as e:
        msg = e.msg
        if e.status in (400, 403) and "API key" in msg:
            msg = "Klucz jest nieprawidłowy albo wyłączony. Skopiuj go jeszcze raz z Google AI Studio."
        elif e.status == 429:
            msg = "Klucz działa, ale chwilowo przekroczono limit. Spróbuj za minutę."
        return {"ok": e.status == 429, "error": msg}


def _limits() -> dict:
    return _limits_for(os.getenv("GEMINI_MODEL", "gemini-3.6-flash"))


def _usage_mark_hit(model: str):
    with _usage_lock:
        u = _usage_load()
        d = u.setdefault("days", {}).setdefault(_pacific_now().date().isoformat(), {"req": 0, "in": 0, "out": 0, "err": 0, "kinds": {}})
        d.setdefault("models", {}).setdefault(model, {"req": 0, "in": 0, "out": 0})["limit_hit"] = True
        USAGE.write_text(json.dumps(u), encoding="utf-8")


@app.get("/api/settings/ai/usage")
def ai_usage():
    u = _usage_load()
    now = _pacific_now()
    today = now.date().isoformat()
    days = u.get("days", {})
    reset = (now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).astimezone(timezone.utc)
    last = [(now.date() - timedelta(days=i)).isoformat() for i in range(13, -1, -1)]
    empty = {"req": 0, "in": 0, "out": 0, "err": 0, "kinds": {}}
    t = time.time()
    with _usage_lock:
        minute = [r for r in _recent if t - r[0] < 60]
    # łańcuch modeli (główny + zapasowe) — każdy z osobnym limitem; „pojemność” = ile jeszcze można zrobić
    key = _gemini_key()
    chain = _model_chain(key, os.getenv("GEMINI_API_BASE", "https://generativelanguage.googleapis.com")) if key else [os.getenv("GEMINI_MODEL", "gemini-3.6-flash")]
    tm = (days.get(today, {}) or {}).get("models", {})
    models = []
    for mdl in chain:
        L = _limits_for(mdl, u)
        md = tm.get(mdl, {})
        mm = [r for r in minute if len(r) > 2 and r[2] == mdl]
        hit = bool(md.get("limit_hit"))
        models.append({"model": mdl, "limits": L, "req": md.get("req", 0), "in": md.get("in", 0), "out": md.get("out", 0),
                       "limit_hit": hit, "minute_req": len(mm), "minute_tok": sum(r[1] for r in mm),
                       "left_today": 0 if hit else max(0, L["rpd"] - md.get("req", 0)),
                       "tok_left_minute": max(0, L["tpm"] - sum(r[1] for r in mm)),
                       "req_left_minute": max(0, L["rpm"] - len(mm))})
    cap = {"req_left_today": sum(m["left_today"] for m in models),
           "tok_left_minute": next((m["tok_left_minute"] for m in models if m["left_today"]), 0),
           "model_now": next((m["model"] for m in models if m["left_today"]), None)}
    return {"today": {**empty, **days.get(today, {})}, "limits": _limits(), "models": models, "capacity": cap,
            "minute": {"req": len(minute), "tok": sum(r[1] for r in minute)},
            "reset_at": reset.isoformat().replace("+00:00", "Z"),
            "history": [{"date": d, **{**empty, **days.get(d, {})}} for d in last],
            "model": os.getenv("GEMINI_MODEL", "gemini-3.6-flash")}


# ---------- POGODA (Open-Meteo, bez klucza) — miasto z Ustawień, wynik trzymany 10 min ----------
WX_GEO = os.getenv("WEATHER_GEO_BASE", "https://geocoding-api.open-meteo.com")
WX_API = os.getenv("WEATHER_API_BASE", "https://api.open-meteo.com")
_wx_cache: dict = {}
# kod pogody WMO → (rodzaj dla tła, opis)
_WX = [((0,), "clear", "Bezchmurnie"), ((1,), "clear", "Przeważnie słonecznie"), ((2,), "partly", "Częściowe zachmurzenie"),
       ((3,), "cloudy", "Pochmurno"), ((45, 48), "fog", "Mgła"), ((51, 53, 55, 56, 57), "drizzle", "Mżawka"),
       ((61, 63, 65, 66, 67, 80, 81, 82), "rain", "Deszcz"), ((71, 73, 75, 77, 85, 86), "snow", "Śnieg"),
       ((95, 96, 99), "storm", "Burza")]


def _wx_get(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "Asystent-studenta"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read().decode("utf-8"))


@app.get("/api/weather")
def weather():
    city = (_settings().get("weather_city") or "").strip()
    if not city:
        return {"city": ""}
    hit = _wx_cache.get(city.lower())
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    try:
        geo = _wx_get(f"{WX_GEO}/v1/search?name={urllib.parse.quote(city)}&count=1&language=pl&format=json").get("results") or []
        if not geo:
            return {"city": city, "error": "Nie znaleziono takiego miasta."}
        g = geo[0]
        f = _wx_get(f"{WX_API}/v1/forecast?latitude={g['latitude']}&longitude={g['longitude']}"
                    "&current=temperature_2m,weather_code,cloud_cover,precipitation,is_day,wind_speed_10m&timezone=auto")
        cur = f.get("current") or {}
    except Exception:
        return {"city": city, "error": "Brak połączenia z serwisem pogody."}
    code = int(cur.get("weather_code") or 0)
    kind, label = next(((k, l) for codes, k, l in _WX if code in codes), ("cloudy", "Pochmurno"))
    out = {"city": g.get("name") or city, "temp": round(float(cur.get("temperature_2m") or 0)), "code": code,
           "kind": kind, "label": label, "clouds": cur.get("cloud_cover"), "wind": cur.get("wind_speed_10m"),
           "is_day": bool(cur.get("is_day", 1))}
    _wx_cache[city.lower()] = (time.time(), out)
    return out


class WeatherCity(BaseModel):
    city: str = ""


@app.post("/api/settings/weather")
def set_weather_city(p: WeatherCity):
    st = _settings()
    st["weather_city"] = " ".join(p.city.split())[:80]
    SETTINGS.write_text(json.dumps(st), encoding="utf-8")
    _wx_cache.clear()
    return weather()


# ---------- logo uczelni (pobierane raz, trzymane lokalnie) ----------
LOGOS = DATA_DIR / "logos"


@app.get("/api/unilogo/{domain}")
def uni_logo(domain: str):
    domain = domain.lower()
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", domain) or len(domain) > 80:
        raise HTTPException(400, "Zła domena")
    LOGOS.mkdir(parents=True, exist_ok=True)
    f, miss = LOGOS / (domain + ".img"), LOGOS / (domain + ".miss")
    if not f.exists():
        if miss.exists() and time.time() - miss.stat().st_mtime < 86400:
            raise HTTPException(404, "Brak logo")
        for src in (f"https://www.google.com/s2/favicons?domain={domain}&sz=128",
                    f"https://icons.duckduckgo.com/ip3/{domain}.ico",
                    f"https://{domain}/apple-touch-icon.png"):
            try:
                req = urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0 Asystent"})
                with urllib.request.urlopen(req, timeout=6) as r:
                    b = r.read(512_000)
                if len(b) > 200 and (b[:8] == b"\x89PNG\r\n\x1a\n" or b[:4] == b"\x00\x00\x01\x00"
                                     or b[:3] == b"\xff\xd8\xff" or b[:4] == b"GIF8" or b[8:12] == b"WEBP"):
                    f.write_bytes(b)
                    break
            except Exception:
                continue
        else:
            miss.touch()
            raise HTTPException(404, "Brak logo")
    b = f.read_bytes()
    mt = ("image/png" if b[:4] == b"\x89PNG" else "image/x-icon" if b[:4] == b"\x00\x00\x01\x00"
          else "image/jpeg" if b[:3] == b"\xff\xd8\xff" else "image/gif" if b[:4] == b"GIF8" else "image/webp")
    return Response(b, media_type=mt, headers={"Cache-Control": "public, max-age=604800"})


@app.post("/api/ai/note")
def ai_note(a: AINote):
    key = _gemini_key()
    if not key:
        raise HTTPException(400, "Brak klucza Gemini. Dodaj go w Ustawieniach (⚙ na dole paska menu).")
    if not a.text.strip():
        raise HTTPException(400, "Pusty tekst — nie ma z czego zrobić notatki.")

    prompt = _note_prompt(a.text, a.topic, instructions=a.instructions, style=a.style)

    out = _ai_call([{"text": prompt}], kind="note", max_tokens=16384, timeout=240, complete=True)

    return {"html": _clean_ai_html(out)}


# styl „matematyczny — krok po kroku”: rozbicie tematu na czynniki pierwsze i pokazanie każdego przekształcenia
MATH_RULE = ("\nSTYL: NOTATKA MATEMATYCZNA KROK PO KROKU — najważniejsze jest, żeby student zrozumiał, JAK się liczy:\n"
             "- Każdą metodę / typ zadania rozbij na czynniki pierwsze: najpierw intuicja (po co to jest i co oznacza, 1–3 zdania prostym językiem), "
             "potem potrzebne pojęcia i wzory z objaśnieniem KAŻDEGO symbolu, potem algorytm jako lista numerowana <ol> kroków.\n"
             "- Do każdej metody co najmniej jeden PRZYKŁAD ROZWIĄZANY KROK PO KROKU: <h4>PRZYKŁAD</h4>, treść zadania, a potem <ol>, gdzie "
             "każdy krok to jedno przekształcenie zapisane w LaTeX ($…$ albo $$…$$) i obok krótko, CO robimy i DLACZEGO (np. „mnożymy 2. wiersz przez 3, "
             "żeby wyzerować…”). Nie przeskakuj obliczeń — pokaż wszystkie działania pośrednie, także proste rachunki.\n"
             "- Wynik wyróżnij <mark>, a na końcu przykładu sprawdzenie (podstawienie, kontrola wymiaru, szacunek).\n"
             "- Dodaj <h4>TYPOWE BŁĘDY</h4> (czego się pilnować) i <h4>ĆWICZENIE</h4>: 2–3 zadania do samodzielnego rozwiązania z odpowiedziami "
             "i krótką wskazówką w zagnieżdżonym punkcie.\n"
             "- Macierze zapisuj jako \\begin{bmatrix}…\\end{bmatrix}, ułamki \\frac{}{}; wynik i kluczowe elementy możesz wyróżnić \\boxed{} "
             "albo \\colorbox{#5A4A22}{$…$}.\n")


def _style_rule(style: str) -> str:
    return MATH_RULE if (style or "").lower() == "math" else ""


HTML_RULE = ("Odpowiedz WYŁĄCZNIE treścią notatki w prostym HTML, używając tylko tagów: <h3>, <h4>, <p>, <ul>, <ol>, <li>, "
             "<strong>, <em>, <mark>. Bez atrybutów style/class, bez komentarzy, wstępu i znaczników ```. "
             "Pisz wyłącznie poprawną polszczyzną alfabetem łacińskim — żadnych słów cyrylicą ani w innych językach (poza "
             "terminami fachowymi zapisanymi w <em>). W $…$ umieszczaj tylko matematykę — zwykłe liczby w tekście pisz bez dolarów.")


def _ai_call(parts: list, kind: str, max_tokens: int = 8192, timeout: int = 180, complete: bool = False) -> str:
    """complete=True: gdy odpowiedź urwie się na limicie tokenów, prosimy o ciąg dalszy (do 6 razy) — notatka obejmuje całość materiału."""
    if not _gemini_key():
        raise HTTPException(400, "Brak klucza Gemini. Dodaj go w Ustawieniach (⚙ na dole paska menu).")
    try:
        out = gemini(parts, max_tokens=max_tokens, temperature=0.4, timeout=timeout, kind=kind)
        for _ in range(6 if complete else 0):
            if _last_model.get("finish") != "MAX_TOKENS":
                break
            more = gemini(parts + [{"text": "\n\nPoniżej jest początek Twojej notatki, który urwał się na limicie długości:\n<<<\n"
                                    + out[-12000:] + "\n>>>\nKontynuuj DOKŁADNIE od miejsca urwania (bez powtarzania tego, co już jest, "
                                    "bez wstępu), w tym samym formacie HTML, aż do końca materiału."}],
                          max_tokens=max_tokens, temperature=0.4, timeout=timeout, kind=kind)
            out += more
        return out
    except GeminiError as e:
        if e.status in (429, 503):
            raise HTTPException(503, "Model Gemini jest chwilowo przeciążony albo wyczerpano limit. Spróbuj ponownie za chwilę.")
        raise HTTPException(400 if e.status == 400 else 502, e.msg)


def _doc_bytes(url: str) -> tuple[bytes, str]:
    """Plik z bloku „Osadź / PDF”: wgrany (uploads/…) albo link http(s) do PDF."""
    url = (url or "").strip()
    if re.match(r"^https?://", url, re.I):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 Asystent"})
            with urllib.request.urlopen(req, timeout=30) as r:
                b = r.read(20 * 1024 * 1024 + 1)
        except Exception as e:
            raise HTTPException(400, f"Nie udało się pobrać pliku z linku: {e}")
    else:
        f = UPLOAD_DIR / os.path.basename(url.split("?")[0].split("#")[0])
        if not f.is_file():
            raise HTTPException(404, "Nie znaleziono pliku — wgraj PDF jeszcze raz.")
        b = f.read_bytes()
    if len(b) > 20 * 1024 * 1024:
        raise HTTPException(413, "Plik jest za duży dla AI (limit 20 MB) — podziel go albo wgraj mniejszy.")
    mt = ("application/pdf" if b[:4] == b"%PDF" else "image/png" if b[:4] == b"\x89PNG" else "image/jpeg" if b[:3] == b"\xff\xd8\xff"
          else "image/webp" if b[8:12] == b"WEBP" else "")
    if not mt:
        raise HTTPException(400, "To nie jest PDF ani obraz — AI potrzebuje pliku PDF (albo zdjęcia).")
    return b, mt


class AIDocNote(BaseModel):
    url: str
    instructions: str = ""
    topic: str = ""
    style: str = ""


@app.post("/api/ai/pdf-note")
def ai_pdf_note(a: AIDocNote):
    """Notatka do nauki z wgranego PDF (Gemini czyta plik bezpośrednio — także skany, wzory i tabele)."""
    b, mt = _doc_bytes(a.url)
    topic = a.topic.strip()
    prompt = ("Jesteś doświadczonym korepetytorem akademickim. Na podstawie załączonego dokumentu (materiały z zajęć) "
              "przygotuj PEŁNĄ, uporządkowaną notatkę do nauki na studia.\n"
              + (f"Temat: „{topic}”.\n" if topic else "")
              + _instr_line(a.instructions) +
              "Zasady:\n- Pisz po polsku, rzeczowo i zrozumiale.\n"
              "- Opieraj się na treści dokumentu; nie zmyślaj faktów. Zachowaj definicje, wzory, daty, nazwiska i przykłady.\n"
              "- Przejdź przez CAŁY dokument — od pierwszej do ostatniej strony, każdą sekcję i każdy slajd. Niczego nie pomijaj "
              "i nie kończ wcześniej; kolejność sekcji jak w dokumencie.\n"
              "- Jeśli w dokumencie są pytania (kontrolne, egzaminacyjne, zadania) — wypisz je wyraźnie i podaj odpowiedzi lub rozwiązania.\n"
              + READABLE_RULE + _style_rule(a.style) + FIGURE_RULE + HTML_RULE)
    out = _ai_call([{"inline_data": {"mime_type": mt, "data": base64.b64encode(b).decode()}}, {"text": prompt}], kind="pdf",
                   max_tokens=32768, timeout=420, complete=True)
    return {"html": _clean_ai_html(out)}


class AIPhotos(BaseModel):
    images: list[str]          # zdjęcia JPEG/PNG/WebP (base64 albo data:…), już zmniejszone w przeglądarce
    topic: str = ""
    instructions: str = ""
    style: str = ""


MAX_PHOTOS = 30
MAX_PHOTOS_BYTES = 18 * 1024 * 1024    # zapytanie do Gemini z plikami w treści może mieć do 20 MB


@app.post("/api/ai/photos-note")
def ai_photos_note(a: AIPhotos):
    """Notatka do nauki z kilku–kilkunastu zdjęć (tablica, zeszyt, slajdy, książka, zadania) — także pismo odręczne."""
    if not a.images:
        raise HTTPException(400, "Dodaj przynajmniej jedno zdjęcie.")
    if len(a.images) > MAX_PHOTOS:
        raise HTTPException(400, f"Najwyżej {MAX_PHOTOS} zdjęć naraz — podziel je na dwie notatki.")
    parts, total = [], 0
    for i, raw in enumerate(a.images, 1):
        mt = "image/jpeg"
        m = re.match(r"data:(image/(?:jpeg|png|webp));base64,", raw)
        if m:
            mt, raw = m.group(1), raw[m.end():]
        elif raw.startswith("data:"):
            raise HTTPException(400, f"Zdjęcie {i}: nieobsługiwany format (JPG, PNG albo WebP).")
        total += len(raw) * 3 // 4
        if total > MAX_PHOTOS_BYTES:
            raise HTTPException(413, "Zdjęcia są razem za duże — dodaj mniej zdjęć naraz.")
        parts += [{"text": f"Zdjęcie {i}:"}, {"inline_data": {"mime_type": mt, "data": raw}}]
    topic = a.topic.strip()
    n = len(a.images)
    prompt = ("Jesteś doświadczonym korepetytorem akademickim. Powyżej jest " + (f"{n} zdjęć" if n > 1 else "zdjęcie")
              + " materiałów do nauki (np. tablica z wykładu, odręczne notatki z zeszytu, slajdy z rzutnika, strony książki, "
              "kartka z zadaniami) — w podanej kolejności. Na ich podstawie przygotuj PEŁNĄ, uporządkowaną notatkę do nauki na studia.\n"
              + (f"Temat: „{topic}”.\n" if topic else "")
              + _instr_line(a.instructions) +
              "Zasady:\n- Pisz po polsku, rzeczowo i zrozumiale.\n"
              "- Odczytaj dokładnie CAŁĄ treść ze wszystkich zdjęć, także pismo odręczne, wzory, tabele i podpisy rysunków. "
              "Zdjęcia mogą być krzywe, pod kątem albo z odbiciami — odczytaj tekst mimo to. Fragment naprawdę nieczytelny oznacz [nieczytelne] "
              "zamiast zgadywać.\n"
              "- Treść z kolejnych zdjęć połącz w jedną spójną notatkę: bez powtórzeń, w logicznej kolejności, bez pisania „na zdjęciu 3”.\n"
              "- Opieraj się na treści zdjęć; nie zmyślaj faktów. Zachowaj definicje, wzory, oznaczenia, przykłady i wyniki.\n"
              "- Gdy na zdjęciach są zadania lub przykłady obliczeniowe — rozpisz rozwiązanie krok po kroku, każde przekształcenie osobno, "
              "z krótkim wyjaśnieniem, co robimy i dlaczego; sprawdź wynik. Błąd w zapisie z tablicy lub zeszytu popraw i zaznacz to.\n"
              "- Jeśli są pytania (kontrolne, egzaminacyjne) — wypisz je wyraźnie i podaj odpowiedzi.\n"
              + READABLE_RULE + _style_rule(a.style)
              + FIGURE_RULE.replace("z dokumentu", "ze zdjęć").replace("N to numer strony PDF (od 1)", "N to numer zdjęcia (od 1)")
                           .replace("względem tej strony", "względem tego zdjęcia").replace("Najwyżej 12", "Najwyżej 8")
              + HTML_RULE)
    out = _ai_call(parts + [{"text": prompt}], kind="photos", max_tokens=32768, timeout=420, complete=True)
    return {"html": _clean_ai_html(out)}


# układ notatki do czytania: numerowane sekcje (nagłówek na środku), podsekcje WERSALIKAMI, listy „pojęcie – wyjaśnienie”
# rysunki z PDF: AI wskazuje stronę i ramkę, aplikacja wycina obraz ze strony i wstawia go do notatki
FIGURE_RULE = ("- Elementy graficzne z dokumentu, których nie da się dobrze oddać samym tekstem lub tabelą, a pomagają w nauce — "
               "wykresy, schematy, diagramy, rysunki techniczne i poglądowe, ilustracje zjawisk, mapy, zdjęcia preparatów lub urządzeń, "
               "skomplikowane wzory i przekształcenia zapisane jako obraz, oś czasu, drzewo pojęć — wstaw w odpowiednim miejscu notatki "
               "jako osobny akapit dokładnie w formie: <p>[[RYSUNEK strona=N ramka=ymin,xmin,ymax,xmax | krótki podpis]]</p> — "
               "N to numer strony PDF (od 1), ramka to współrzędne 0–1000 względem tej strony, ciasno obejmujące cały element z opisami osi "
               "i legendą (bez sąsiedniego tekstu). Pomijaj logotypy, ozdobniki, zdjęcia tytułowe i zwykłe tabele z tekstem (te przepisz jako <table>). "
               "Najwyżej 12 elementów, a pod każdym jedno zdanie, co z niego wynika. "
               "Gdy rysunek jest niewielki lub pionowy, a obok przyda się jego krótkie omówienie (2–5 zdań lub punktów, np. opis osi, etapów, części), "
               "dopisz na końcu znacznika „| obok”: <p>[[RYSUNEK strona=N ramka=... | podpis | obok]]</p> — wtedy obraz stanie po prawej, "
               "a omówienie napisz zaraz po znaczniku (zanim zaczniesz kolejny nagłówek). Duże, szerokie wykresy zostaw bez „obok”.\n")


READABLE_RULE = ("Układ notatki do NAUKI (oparty na badaniach: sygnalizacja kluczowych treści, dzielenie na małe porcje, "
                 "aktywne przypominanie) — trzymaj się go dokładnie:\n"
                 "- Każda główna sekcja zaczyna się nagłówkiem <h3> z numerem, np. <h3>1. Pojęcie rynku</h3>.\n"
                 "- Pod nią 1–2 zdania wprowadzenia <p>, w których najważniejsze pojęcie jest w <strong>.\n"
                 "- Podsekcje jako krótkie <h4> pisane WERSALIKAMI (np. <h4>DEFINICJE</h4>, <h4>WZORY</h4>, <h4>PRZYKŁADY</h4>).\n"
                 "- Treść jako listy <ul>; JEDNA myśl na punkt. Punkt zaczyna się pogrubionym pojęciem, potem półpauza i krótkie, "
                 "jasne wyjaśnienie: <li><strong>Prawo popytu</strong> – …</li>. Szczegóły i składniki wzoru jako lista zagnieżdżona.\n"
                 "- Najważniejsze frazy do zapamiętania (kluczowa zależność, wynik, wyjątek, częsty błąd) zaznacz <mark>…</mark> — "
                 "oszczędnie, 1–3 na sekcję. Terminy obce i cytaty w <em>.\n"
                 "- Do trudniejszych pojęć dodaj krótki przykład z życia (punkt zaczynający się od <strong>Przykład:</strong>).\n"
                 "- Proste wzory zapisuj w zwykłym tekście (np. Qd = f(P)). Matematykę z indeksami, ułamkami, potęgami, pierwiastkami, "
                 "sumami, całkami, macierzami itp. zapisuj w LaTeX: w linii między pojedynczymi znakami dolara $a_{ik} = b_{ik}$, "
                 "a większe wzory i macierze jako osobny akapit między podwójnymi dolarami, np. <p>$$A^T = \\begin{bmatrix} -1 & 2 \\\\ 3 & -4 \\end{bmatrix}$$</p>. "
                 "Nigdy nie wstawiaj LaTeX-u w <code>, <mark> ani <strong>; nie używaj \\( \\) ani \\[ \\]. Zawsze objaśnij każdy symbol.\n"
                 "- Na końcu: <h3>Najważniejsze do zapamiętania</h3> (3–7 punktów), a potem <h3>Sprawdź się</h3> — 4–8 pytań "
                 "kontrolnych jako lista, każde z odpowiedzią w zagnieżdżonym punkcie (do samodzielnego przepytania się).\n")


def _improve_prompt(html: str, instructions: str, fmt: str = "html", style: str = "") -> str:
    return ("Jesteś doświadczonym korepetytorem akademickim i redaktorem. Ulepsz poniższą notatkę studenta, tak żeby była "
            "lepsza do nauki i przyjemna w czytaniu: przejrzysta struktura, poprawiony język i błędy, uzupełnione oczywiste luki i "
            "skróty myślowe, wyróżnione kluczowe pojęcia.\n"
            + _instr_line(instructions)
            + (READABLE_RULE if fmt == "html" else "") + _style_rule(style) +
            "Zasady:\n- Zachowaj WSZYSTKIE fakty, definicje, wzory, daty i przykłady — nic merytorycznego nie usuwaj.\n"
            "- Nie zmyślaj nowych faktów; dopowiedzenia tylko oczywiste i zgodne z treścią.\n"
            "- Znaczniki w postaci [[OBRAZ 1]], [[OBRAZ 2]]… to obrazy — zostaw je bez zmian, każdy w osobnym akapicie, w sensownym miejscu.\n"
            + (HTML_RULE if fmt == "html" else "Odpowiedz WYŁĄCZNIE treścią notatki w Markdown (###, -, **), bez wstępu.")
            + "\n\nNotatka:\n" + html)


class AIImprove(BaseModel):
    html: str
    instructions: str = ""
    style: str = ""


class AIInsert(BaseModel):
    context: str
    instructions: str = ""
    focus: str = ""
    title: str = ""
    in_list: bool = False


def _insert_prompt(a: AIInsert, fmt: str = "html") -> str:
    """Dopisek w konkretnym miejscu notatki: temat z okolic znacznika [[TUTAJ]], zwracamy tylko nowy fragment."""
    task = a.instructions.strip() or "dopisz to, czego w tym miejscu brakuje (np. przykład, definicję albo jaśniejsze wyjaśnienie)"
    return ("Jesteś doświadczonym korepetytorem akademickim. Poniżej fragment notatki studenta" + (f" „{a.title}”" if a.title else "") +
            " w HTML. Znacznik [[TUTAJ]] pokazuje dokładne miejsce, w którym student chce dopisać treść.\n"
            "1) Z treści wokół znacznika (najbliższy nagłówek, akapit i punkty przed i po nim) ustal, jakiego tematu i pojęcia dotyczy to miejsce.\n"
            f"2) Zadanie studenta: {task}.\n"
            + (f"3) Student zaznaczył fragment: „{a.focus}” — dopisek ma dotyczyć właśnie jego.\n" if a.focus else "") +
            "Zasady:\n- Napisz WYŁĄCZNIE nowy fragment do wstawienia w to miejsce — nie powtarzaj ani nie przepisuj istniejącej notatki, bez wstępu i komentarzy.\n"
            "- Merytorycznie poprawnie, w tym samym stylu i języku co notatka (po polsku). Zwięźle: zwykle 2–6 punktów albo 1–3 krótkie akapity, chyba że zadanie mówi inaczej.\n"
            "- Kluczowe pojęcie pogrub <strong>, najważniejszą frazę oszczędnie <mark>. Przykład zaczynaj od <strong>Przykład:</strong>.\n"
            "- Matematykę z indeksami, ułamkami, potęgami czy macierzami zapisuj w LaTeX: w linii $…$, większe wzory jako osobny akapit $$…$$; LaTeX nigdy w <code>, <mark> ani <strong>.\n"
            + ("- Znacznik stoi w punkcie listy: zwróć WYŁĄCZNIE elementy <li>…</li> (mogą zawierać zagnieżdżone <ul>), bez otaczającego <ul>.\n" if a.in_list else "")
            + (HTML_RULE if fmt == "html" else "Odpowiedz w Markdown, bez wstępu.") +
            "\n\nNOTATKA:\n" + a.context[:20_000])


@app.post("/api/ai/insert")
def ai_insert(a: AIInsert):
    if "[[TUTAJ]]" not in a.context:
        raise HTTPException(400, "Brak miejsca do dopisania.")
    out = _ai_call([{"text": _insert_prompt(a)}], kind="insert", max_tokens=4096, timeout=120)
    return {"html": _clean_ai_html(out)}


@app.post("/api/ai/insert/prompt")
def ai_insert_prompt(a: AIInsert):
    """Tryb bez klucza: polecenie do wklejenia w zwykły czat."""
    return {"prompt": _insert_prompt(a, "markdown")}


class ChatMsg(BaseModel):
    role: str
    text: str


class AIChat(BaseModel):
    title: str = ""
    note: str = ""
    quote: str = ""
    messages: list[ChatMsg] = []


@app.post("/api/ai/chat")
def ai_chat(a: AIChat):
    """Asystent nauki: rozmowa o otwartej notatce (Gemini zna jej treść; zaznaczony fragment = o co pytamy)."""
    if not a.messages or a.messages[-1].role != "user":
        raise HTTPException(400, "Brak pytania.")
    talk = "\n".join(("STUDENT: " if m.role == "user" else "ASYSTENT: ") + m.text[:6000] for m in a.messages[-12:])
    prompt = ("Jesteś cierpliwym korepetytorem akademickim w aplikacji do nauki. Student uczy się z notatki" + (f" „{a.title}”" if a.title else "") +
              " i zadaje pytania. Odpowiadaj po polsku, konkretnie i zrozumiale — jak dobry nauczyciel: najpierw krótka odpowiedź, potem "
              "wyjaśnienie, w razie potrzeby przykład. Opieraj się na notatce; gdy czegoś w niej nie ma, możesz użyć ogólnej wiedzy, "
              "ale zaznacz to krótko. Gdy student prosi o przepytanie — zadawaj po jednym pytaniu i oceniaj jego odpowiedź.\n"
              "- Zwięźle: zwykle 3–10 zdań lub kilka punktów. Kluczowe pojęcia w <strong>, najważniejszą frazę oszczędnie w <mark>.\n"
              "- Matematykę z indeksami, ułamkami, potęgami czy macierzami zapisuj w LaTeX: w linii $…$, większe wzory jako osobny akapit $$…$$.\n"
              "Odpowiedz WYŁĄCZNIE treścią odpowiedzi w prostym HTML (tagi: <p>, <ul>, <ol>, <li>, <strong>, <em>, <mark>, <h4>), bez wstępu typu „Oto odpowiedź”.\n\n"
              "NOTATKA STUDENTA:\n" + (a.note[:60_000] or "(pusta)") +
              (f"\n\nSTUDENT ZAZNACZYŁ FRAGMENT (pytanie dotyczy jego): „{a.quote[:1500]}”" if a.quote else "") +
              "\n\nROZMOWA:\n" + talk + "\nASYSTENT:")
    out = _ai_call([{"text": prompt}], kind="chat", max_tokens=3072, timeout=90)
    return {"html": _clean_ai_html(out)}


class AITopicNote(BaseModel):
    topic: str
    instructions: str = ""
    style: str = ""
    context: str = ""   # tytuł notatki / zeszytu — pomaga ustalić dziedzinę


def _topic_prompt(a: AITopicNote, fmt: str = "html") -> str:
    """Notatka od zera z samego tematu (z wiedzy Gemini) — poziom i sposób tłumaczenia wg wskazówek studenta."""
    return ("Jesteś świetnym korepetytorem, który potrafi wytłumaczyć każdy temat. Student prosi o notatkę do nauki OD ZERA na temat: "
            f"„{a.topic.strip()[:300]}”" + (f" (kontekst: {a.context.strip()[:200]})" if a.context.strip() else "") + ".\n"
            + _instr_line(a.instructions) +
            "Zasady:\n- Zacznij od intuicji i najprostszego wyjaśnienia, potem stopniowo dokładniej; każde nowe pojęcie zdefiniuj, zanim go użyjesz.\n"
            "- Gdy student prosi o proste wyjaśnienie (np. „jak dla laika”, „jak dla dziecka”), pisz bardzo prostym językiem, krótkimi zdaniami, "
            "z analogiami z codziennego życia — ale merytorycznie poprawnie.\n"
            "- Dawaj konkretne przykłady; pisz tylko sprawdzoną, standardową wiedzę akademicką, bez zmyślania.\n"
            + (READABLE_RULE if fmt == "html" else "") + _style_rule(a.style)
            + (HTML_RULE if fmt == "html" else "Odpowiedz WYŁĄCZNIE treścią notatki w Markdown (###, -, **), bez wstępu."))


@app.post("/api/ai/topic-note")
def ai_topic_note(a: AITopicNote):
    if not a.topic.strip():
        raise HTTPException(400, "Podaj temat notatki.")
    out = _ai_call([{"text": _topic_prompt(a)}], kind="note", max_tokens=16384, timeout=240, complete=True)
    return {"html": _clean_ai_html(out)}


@app.post("/api/ai/topic-note/prompt")
def ai_topic_note_prompt(a: AITopicNote):
    """Tryb bez klucza: polecenie do wklejenia w zwykły czat."""
    if not a.topic.strip():
        raise HTTPException(400, "Podaj temat notatki.")
    return {"prompt": _topic_prompt(a, "markdown")}


EXAM_KIND = {"kolokwium": "kolokwium", "zaliczenie": "zaliczenie", "egzamin": "egzamin", "wejsciowka": "wejściówkę"}


class AIExamNote(BaseModel):
    note_ids: list[int]
    kind: str = "kolokwium"     # kolokwium | zaliczenie | egzamin | wejsciowka
    sure: str = ""              # tematy, które na pewno będą — po jednym w linii
    instructions: str = ""
    style: str = ""
    date: str = ""              # termin (opcjonalnie) — do planu nauki


def _exam_material(a: AIExamNote) -> tuple[str, list[str]]:
    if not a.note_ids:
        raise HTTPException(400, "Zaznacz co najmniej jedną notatkę.")
    parts, titles, total = [], [], 0
    for nid in a.note_ids[:40]:
        title, text = quiz.load_note(nid)
        if not text.strip():
            continue
        text = text[:max(0, 260_000 - total)]
        total += len(text)
        titles.append(title or "Bez tytułu")
        parts.append(f"=== MATERIAŁ {len(titles)}: {title or 'Bez tytułu'} ===\n{text}")
        if total >= 260_000:
            break
    if not parts:
        raise HTTPException(400, "Zaznaczone notatki są puste.")
    return "\n\n".join(parts), titles


def _exam_prompt(a: AIExamNote, material: str, fmt: str = "html") -> str:
    kind = EXAM_KIND.get(a.kind, "kolokwium")
    sure = [x.strip(" -•\t") for x in (a.sure or "").splitlines() if x.strip(" -•\t")][:30]
    sure_rule = ("TEMATY, KTÓRE NA PEWNO BĘDĄ (student wie to od prowadzącego — to PRIORYTET):\n"
                 + "\n".join(f"- {x[:300]}" for x in sure) + "\n"
                 "- Każdy z tych tematów opracuj NAJDOKŁADNIEJ ze wszystkich: pełne wyjaśnienie, wszystko, o co można zapytać, "
                 "typowe pytania i zadania z rozwiązaniem, częste błędy. Umieść je NA POCZĄTKU notatki, każdy jako osobną sekcję otoczoną "
                 "znacznikami w osobnych akapitach: <p>[[PEWNE]]</p> … treść sekcji … <p>[[/PEWNE]]</p> (aplikacja wyróżni je ramką „Na pewno będzie”). "
                 "Nagłówek takiej sekcji zacznij od „★ ”. W pozostałej części notatki każde odwołanie do tych tematów zaznacz <mark>.\n"
                 "- Jeśli któregoś z tych tematów nie ma w materiałach, i tak go opracuj z rzetelnej wiedzy akademickiej i dopisz na końcu jego sekcji "
                 "<p><em>(uzupełnione — tego nie było w Twoich notatkach)</em></p>.\n") if sure else ""
    return ("Jesteś doświadczonym wykładowcą i egzaminatorem. Student przygotowuje się na " + kind
            + (f" (termin: {a.date.strip()[:40]})" if a.date.strip() else "") + " i dał Ci swoje notatki z zajęć (poniżej). "
            "Przygotuj z nich JEDNĄ notatkę do nauki na " + kind + " — tylko to, co realnie może się pojawić, ułożone tak, żeby jak najszybciej "
            "i najskuteczniej się tego nauczyć. Przedmiot może być dowolny (ścisły, humanistyczny, prawniczy, medyczny, techniczny…) — "
            "dobierz formę do materiału: definicje, twierdzenia, wzory, procesy, klasyfikacje, daty, autorzy, przepisy, argumenty, typowe zadania.\n"
            + _instr_line(a.instructions) + sure_rule +
            "Zasady:\n- Pisz po polsku. Opieraj się na materiałach; nie zmyślaj. Łącz powtórzenia z różnych notatek w jedno, usuń dygresje i ozdobniki.\n"
            "- Na samym początku krótka sekcja <h3>Plan nauki</h3>: lista 3–6 punktów, czego uczyć się najpierw (od najważniejszego)"
            + (" i jak rozłożyć to do terminu" if a.date.strip() else "") + ".\n"
            "- Potem sekcje tematyczne w kolejności WAŻNOŚCI na " + kind + " (nie w kolejności notatek). Przy nagłówku sekcji oznacz szansę pojawienia się: "
            "„★★★” (prawie na pewno), „★★” (prawdopodobne), „★” (warto znać), np. <h3>2. Granica ciągu ★★★</h3>.\n"
            "- W każdej sekcji: najważniejsze pojęcia i fakty (krótko), to, o co prowadzący zwykle pyta, oraz — gdy przedmiot to ma — typowe zadanie "
            "z rozwiązaniem krok po kroku.\n"
            "- Na końcu: <h3>Pytania, które mogą paść</h3> (10–20 pytań z krótkimi odpowiedziami, od najbardziej prawdopodobnych), "
            "<h3>Ściąga — najważniejsze w pigułce</h3> (zwięzła lista samych kluczowych faktów/wzorów) i <h3>Lista kontrolna przed " + kind + "</h3> "
            "(punkty do odhaczenia: „umiem …”).\n"
            + (READABLE_RULE if fmt == "html" else "") + _style_rule(a.style)
            + (HTML_RULE if fmt == "html" else "Odpowiedz WYŁĄCZNIE treścią notatki w Markdown (###, -, **), bez wstępu; znaczniki [[PEWNE]] i [[/PEWNE]] wstaw w osobnych liniach.")
            + "\n\nMATERIAŁY STUDENTA:\n" + material)


@app.post("/api/ai/exam-note")
def ai_exam_note(a: AIExamNote):
    """Notatka na kolokwium / zaliczenie z kilku notatek: wybór tego, co może paść, priorytety, pewniaki wyróżnione."""
    material, titles = _exam_material(a)
    out = _ai_call([{"text": _exam_prompt(a, material)}], kind="exam", max_tokens=32768, timeout=420, complete=True)
    return {"html": _clean_ai_html(out), "sources": titles}


@app.post("/api/ai/exam-note/prompt")
def ai_exam_note_prompt(a: AIExamNote):
    """Tryb bez klucza: polecenie do wklejenia w zwykły czat."""
    material, _ = _exam_material(a)
    return {"prompt": _exam_prompt(a, material[:120_000], "markdown")}


@app.post("/api/ai/improve")
def ai_improve(a: AIImprove):
    if not re.sub(r"<[^>]+>|\[\[OBRAZ \d+\]\]|\s", "", a.html):
        raise HTTPException(400, "Ta notatka jest pusta — nie ma czego poprawiać.")
    out = _ai_call([{"text": _improve_prompt(a.html[:200_000], a.instructions, style=a.style)}], kind="improve", max_tokens=24576, timeout=300, complete=True)
    return {"html": _clean_ai_html(out)}


@app.post("/api/ai/improve/prompt")
def ai_improve_prompt(a: AIImprove):
    """Tryb bez klucza: polecenie poprawki do wklejenia w zwykły czat."""
    return {"prompt": _improve_prompt(a.html[:200_000], a.instructions, "markdown", a.style)}


# ---------- EKSPORT / IMPORT danych (ZIP: baza + załączniki) ----------
@app.post("/api/export")
def export_data():
    # spójna kopia bazy przez sqlite backup API, zapis do folderu Pobrane
    out_dir = Path.home() / "Downloads"
    if not out_dir.is_dir():
        out_dir = Path.home()
    out = out_dir / f"asystent-kopia-{date.today().isoformat()}.zip"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        tmp = DATA_DIR / "export.tmp.db"
        src, dst = sqlite3.connect(DB_PATH), sqlite3.connect(tmp)
        with dst:
            src.backup(dst)
            try:   # sesja serwera kont nie trafia do kopii (plik bywa przekazywany dalej)
                dst.execute("DELETE FROM sync_state WHERE k IN ('token','cloud')")
            except sqlite3.Error:
                pass
        src.close(); dst.close()
        z.write(tmp, "asystent.db"); tmp.unlink()
        for f in (UPLOAD_DIR.iterdir() if UPLOAD_DIR.is_dir() else []):
            if f.is_file():
                z.write(f, "uploads/" + f.name)
        for f in (DATA_DIR / "recordings").glob("*/*"):
            z.write(f, f"recordings/{f.parent.name}/{f.name}")
    return {"path": str(out)}


class ImportData(BaseModel):
    filename: str
    data: str            # base64: .zip z eksportu albo sam plik asystent.db


@app.post("/api/import")
def import_data(u: ImportData):
    raw = u.data.split(",", 1)[1] if u.data.startswith("data:") else u.data
    try:
        blob = base64.b64decode(raw)
    except Exception:
        raise HTTPException(400, "Niepoprawne dane pliku.")
    files: dict[str, bytes] = {}
    if blob[:4] == b"PK\x03\x04":
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            for n in z.namelist():
                if n == "asystent.db" or (n.startswith(("uploads/", "recordings/")) and not n.endswith("/")):
                    files[n] = z.read(n)
    else:
        files["asystent.db"] = blob
    db = files.get("asystent.db", b"")
    if not db.startswith(b"SQLite format 3\x00"):
        raise HTTPException(400, "To nie jest kopia Asystenta (brak bazy asystent.db).")
    # baza działa w trybie WAL (otwarte połączenia trzymają pliki -wal/-shm, na Windows nie da się ich podmienić):
    # kopię wgrywamy i zapasową robimy mechanizmem kopii SQLite, a nie podmianą pliku
    tmp = DB_PATH.with_suffix(".import.db")
    tmp.write_bytes(db)
    try:
        if DB_PATH.exists():
            cur, bak = sqlite3.connect(DB_PATH), sqlite3.connect(DB_PATH.with_suffix(".db.bak"))
            try:
                cur.backup(bak)   # stara baza na wszelki wypadek
            finally:
                cur.close(); bak.close()
        src, dst = sqlite3.connect(tmp), sqlite3.connect(DB_PATH, timeout=30)
        try:
            src.backup(dst)
        finally:
            src.close(); dst.close()
    finally:
        tmp.unlink(missing_ok=True)
    for n, b in files.items():
        if n.startswith("uploads/"):
            UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
            (UPLOAD_DIR / os.path.basename(n)).write_bytes(b)
        elif n.startswith("recordings/") and n.count("/") == 2:
            rid, name = n.split("/")[1:]
            if rid.isdigit():
                d = DATA_DIR / "recordings" / rid
                d.mkdir(parents=True, exist_ok=True)
                (d / os.path.basename(name)).write_bytes(b)
    init_all()   # migracje, tabele i triggery, jeśli kopia jest ze starszej wersji
    return {"ok": True, "uploads": sum(n.startswith("uploads/") for n in files)}


# ---------- SUMMARY (dashboard) ----------
@app.get("/api/summary")
def summary():
    today = date.today().isoformat()
    month = today[:7]
    with get_conn() as c:
        inc = c.execute("SELECT COALESCE(SUM(amount),0) s FROM transactions WHERE type='income'").fetchone()["s"]
        exp = c.execute("SELECT COALESCE(SUM(amount),0) s FROM transactions WHERE type='expense'").fetchone()["s"]
        m_inc = c.execute("SELECT COALESCE(SUM(amount),0) s FROM transactions WHERE type='income' AND date LIKE ?", (month + "%",)).fetchone()["s"]
        m_exp = c.execute("SELECT COALESCE(SUM(amount),0) s FROM transactions WHERE type='expense' AND date LIKE ?", (month + "%",)).fetchone()["s"]
        today_total = c.execute("SELECT COUNT(*) n FROM tasks WHERE date=?", (today,)).fetchone()["n"]
        today_done = c.execute("SELECT COUNT(*) n FROM tasks WHERE date=? AND done=1", (today,)).fetchone()["n"]
        by_source = rows(c.execute("""
            SELECT s.name, COALESCE(SUM(t.amount),0) total
            FROM sources s LEFT JOIN transactions t ON t.source_id=s.id AND t.type='income'
            GROUP BY s.id ORDER BY total DESC"""))
    return {
        "balance": inc - exp,
        "month_income": m_inc, "month_expense": m_exp, "month_net": m_inc - m_exp,
        "today_tasks": today_total, "today_done": today_done,
        "income_by_source": by_source,
        "today": today, "month": month,
    }


# ---------- NAGRANIA WYKŁADÓW (tylko aplikacja desktop) ----------
@app.get("/api/config")
def config():
    cloud = _settings().get("cloud_url") or os.getenv("ASYSTENT_CLOUD_URL", "https://zenexus.pl/asystent")
    for old in ("bte-poland.pl", "zenfix.pl"):   # serwer przeniesiony na zenexus.pl (to samo konto i dane)
        cloud = cloud.replace(old, "zenexus.pl")
    return {"desktop": bool(os.getenv("ASYSTENT_DESKTOP")), "gemini": bool(_gemini_key()), "cloud_url": cloud.rstrip("/"),
            "version": aktualizacje.app_version(), "windows": os.name == "nt", "web": bool(os.getenv("ASYSTENT_WEB")),
            "frameless": bool(os.getenv("ASYSTENT_FRAMELESS"))}


class CloudUrl(BaseModel):
    url: str


@app.post("/api/settings/cloud")
def set_cloud(p: CloudUrl):
    url = p.url.strip().rstrip("/")
    if url and not re.match(r"^https?://[^\s/]+", url):
        raise HTTPException(400, "Adres musi zaczynać się od http:// albo https://")
    st = _settings()
    st["cloud_url"] = url
    SETTINGS.write_text(json.dumps(st), encoding="utf-8")
    return config()


import nagrania   # noqa: E402  (po definicji gemini — moduł z niego korzysta)
import usos   # noqa: E402
import finanse   # noqa: E402
import zadania   # noqa: E402
import quiz   # noqa: E402
import komunikacja   # noqa: E402
import aktualizacje   # noqa: E402
import sync   # noqa: E402
import importer   # noqa: E402


def init_all():
    """Wszystkie tabele, migracje i triggery synchronizacji dla bieżącego katalogu danych."""
    init_db()
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    finanse.init()
    zadania.init()
    quiz.init()
    komunikacja.init()
    sync.setup()
    with get_conn() as c:
        dedupe_tasks(c)


sync.setup()
with get_conn() as _c:
    dedupe_tasks(_c)   # po utworzeniu wszystkich tabel (finanse, zadania)
app.include_router(nagrania.router)
app.include_router(usos.router)
app.include_router(finanse.router)
app.include_router(zadania.router)
app.include_router(quiz.router)
app.include_router(komunikacja.router)
app.include_router(aktualizacje.router)
app.include_router(sync.router)
app.include_router(importer.router)
