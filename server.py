#!/usr/bin/env python3
"""
Emma's Health & Gut Rhythm Local Web Server
Runs a lightweight local HTTP server on port 8000 with a dedicated
AI Proxy endpoint for Google Gemini API integration and local key storage.
"""
import http.server
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import socketserver
import os
import sys
import json
import sqlite3
import datetime
import re
import tempfile
import signal
import threading
import urllib.request
import urllib.error
import urllib.parse

PORT = int(os.environ.get('PORT', 8000))
DIRECTORY = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get('DATA_DIR', DIRECTORY)
if not os.path.exists(DATA_DIR):
    os.makedirs(DATA_DIR, exist_ok=True)

KEY_FILE = os.path.join(DATA_DIR, ".gemini_key")
DB_FILE = os.path.join(DATA_DIR, "emma_health.db")
BACKUP_FILE = os.path.join(DATA_DIR, "emma_backup.json")
AUDIT_FILE = os.path.join(DATA_DIR, "checkins_audit.log.jsonl")

# Oura Ring OAuth2 Credentials (Gen 3)
OURA_CLIENT_ID = os.environ.get('OURA_CLIENT_ID', '0b1da539-b6c9-4bbf-b9b0-bb6eb09b857e')
OURA_CLIENT_SECRET = os.environ.get('OURA_CLIENT_SECRET', 'Rtb5la3Qz8Zbg7P64-0twbYggUV4EA_lolH1h58j6zM')
EXPIRED_OURA_TOKENS = {
    "_0XBPWQQ_157e994c-c580-41eb-a083-869f80917326",
    "null",
    "undefined",
    '""',
    "''",
    ""
}
LAST_EXCHANGED_OURA_CODES = {}
OURA_REFRESH_LOCK = threading.Lock()
DB_WRITE_LOCK = threading.Lock()

def compute_cycle_info_for_date(date_str):
    try:
        d = datetime.date.fromisoformat(date_str)
    except Exception:
        d = datetime.date.today()
    if d >= datetime.date(2026, 11, 10):
        anchor = datetime.date(2026, 11, 10)  # Verified Cycle Day 1 (-0.40C Oura plunge)
        day_num = ((d - anchor).days % 28) + 1
    elif d >= datetime.date(2026, 10, 14):
        anchor = datetime.date(2026, 10, 14)  # Verified Cycle Day 1 (-0.68C Oura plunge, 27d cycle)
        day_num = (d - anchor).days + 1
    else:
        anchor = datetime.date(2026, 10, 14)
        day_num = ((d - anchor).days % 28) + 1
    if 1 <= day_num <= 4:
        phase = "menstrual_follicular"
        phase_label = "Menstrual Follicular • Days 1–4 (Silent Period Reset)"
    elif 5 <= day_num <= 13:
        phase = "follicular"
        phase_label = "Rising Follicular • Days 5–13 (Estrogen Ramp)"
    elif 14 <= day_num <= 16:
        phase = "ovulation"
        phase_label = "Ovulation Window"
    elif 17 <= day_num <= 19:
        phase = "luteal"
        phase_label = "Early-Mid Luteal (Progesterone Ramp)"
    elif 20 <= day_num <= 23:
        phase = "luteal"
        phase_label = "Mid-Luteal (Progesterone Peak Window)"
    elif 24 <= day_num <= 27:
        phase = "luteal"
        phase_label = "Late Luteal (Pre-Reset Transition)"
    else:
        phase = "luteal"
        phase_label = "Late Luteal (Silent Period Eve)"
    dom = d.day
    suffix = "st" if (dom % 10 == 1 and dom != 11) else ("nd" if (dom % 10 == 2 and dom != 12) else ("rd" if (dom % 10 == 3 and dom != 13) else "th"))
    display_date = f"{d.strftime('%A')}, {dom}{suffix} {d.strftime('%B')} {d.year}"
    return {
        "cycleDay": day_num,
        "phase": phase,
        "phaseLabel": phase_label,
        "month": d.strftime("%B").lower(),
        "displayDate": display_date
    }

# Remote persistent database support (e.g. Neon, Supabase, or Render PostgreSQL)
DATABASE_URL = (os.environ.get('DATABASE_URL') or '').strip()
LAST_DB_ERROR = None
psycopg2 = None
if DATABASE_URL:
    try:
        import psycopg2
        if DATABASE_URL.startswith("postgres://"):
            DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)
        print("🔌 Remote PostgreSQL DATABASE_URL detected.")
    except ImportError as ie:
        LAST_DB_ERROR = f"psycopg2 not installed: {ie}"
        print(f"⚠️ {LAST_DB_ERROR}; using local SQLite engine.")

def get_db_connection():
    global LAST_DB_ERROR
    if DATABASE_URL and psycopg2:
        try:
            conn_kwargs = {"connect_timeout": 10}
            is_local = ("localhost" in DATABASE_URL or "127.0.0.1" in DATABASE_URL)
            if "sslmode=" not in DATABASE_URL and not is_local:
                conn_kwargs["sslmode"] = "require"
            conn = psycopg2.connect(DATABASE_URL, **conn_kwargs)
            LAST_DB_ERROR = None
            return conn
        except Exception as err:
            LAST_DB_ERROR = str(err)
            print(f"⚠️ Postgres connection failed ({err}); falling back to local SQLite.")
    conn = sqlite3.connect(DB_FILE, timeout=10.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn

def append_to_audit_ledger(entry):
    try:
        with open(AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception as e:
        print(f"⚠️ Audit log write warning: {e}")

def clean_synthetic_text(text):
    if not text or not isinstance(text, str):
        return ''
    cleaned = re.sub(r'Auto-created from Oura Ring daily sync\.+\s*', '', text, flags=re.I).strip()
    return cleaned

def merge_checkin_entries(existing, incoming):
    if not existing:
        res = dict(incoming) if isinstance(incoming, dict) else {}
        res.pop('_explicitSave', None)
        res['symptoms'] = clean_synthetic_text(res.get('symptoms'))
        res['notes'] = clean_synthetic_text(res.get('notes'))
        res['headspaceNotes'] = clean_synthetic_text(res.get('headspaceNotes'))
        return res

    is_explicit = bool(isinstance(incoming, dict) and incoming.get('_explicitSave'))
    merged = dict(existing)

    # 1. Clean synthetic text in both existing and incoming
    for f in ['symptoms', 'notes', 'headspaceNotes']:
        if f in merged:
            merged[f] = clean_synthetic_text(merged.get(f))

    # 2. Non-destructive field merge (with explicit-edit respect for intentional user updates)
    flush_text_keys = {
        'flushTime', 'flushSolution', 'flushAdditiveDose', 'flushOnset',
        'flushConsistency', 'flushOutput', 'flushNotes', 'extraMovementsNotes'
    }
    flush_bool_keys = {
        'aceFlushDone', 'docusateTaken', 'prucaloprideTaken',
        'eaasTaken', 'electrolytesTaken', 'electrolyteBuffered', 'sennaTea'
    }

    for k, v in incoming.items():
        if k == '_explicitSave':
            continue
        if v is None:
            if is_explicit and k == 'flushWaterMl':
                merged[k] = None
            continue

        if k in ['symptoms', 'notes', 'headspaceNotes']:
            incoming_clean = clean_synthetic_text(v)
            existing_val = merged.get(k, '')
            if incoming_clean:
                if is_explicit or not existing_val or len(incoming_clean) >= len(existing_val):
                    merged[k] = incoming_clean
        elif k in flush_text_keys:
            if is_explicit:
                merged[k] = v
            elif isinstance(v, str) and v.strip():
                merged[k] = v
        elif k == 'flushWaterMl':
            if is_explicit:
                merged[k] = v
            elif v:
                merged[k] = v
        elif k in ['movementFrequency', 'diaphragmBloat']:
            if is_explicit:
                merged[k] = v
            elif isinstance(v, (int, float)) and v > 0:
                merged[k] = v
            elif k not in merged:
                merged[k] = v
        elif k == 'movement':
            if is_explicit and v is not None:
                merged[k] = v
            elif v and str(v).strip() and str(v).strip() != 'None':
                merged[k] = v
            elif not merged.get(k):
                merged[k] = v
        elif k in ['flushOutcomes', 'rescueMeds']:
            arr_in = v if isinstance(v, list) else ([v] if v else [])
            if is_explicit:
                merged[k] = [item for item in arr_in if item]
            else:
                arr_ex = merged.get(k) or []
                if not isinstance(arr_ex, list):
                    arr_ex = [arr_ex]
                combined = []
                for item in arr_ex + arr_in:
                    if item and item not in combined:
                        combined.append(item)
                merged[k] = combined
        elif k in ['puffiness', 'exercises', 'moods']:
            arr_ex = merged.get(k) or []
            arr_in = v or []
            if not isinstance(arr_ex, list):
                arr_ex = [arr_ex]
            if not isinstance(arr_in, list):
                arr_in = [arr_in]
            if is_explicit and k in ['puffiness', 'moods']:
                merged[k] = [item for item in arr_in if item]
            else:
                combined = []
                for item in arr_ex + arr_in:
                    if item and item not in combined:
                        combined.append(item)
                merged[k] = combined
        elif k == 'dailyFocus' and isinstance(v, dict):
            ex_focus = merged.get('dailyFocus') or {}
            merged['dailyFocus'] = {**ex_focus, **v}
        elif isinstance(v, bool):
            if is_explicit and k in flush_bool_keys:
                merged[k] = v
            elif v:
                merged[k] = True
            elif k not in merged:
                merged[k] = False
        else:
            merged[k] = v

    return merged

def _upsert_checkin_on_cursor(cur, ph, entry):
    if not isinstance(entry, dict) or not entry.get('date'):
        return False
    d = entry.get('date')

    # 1. Fetch existing record to perform lossless smart merge
    cur.execute(f"SELECT data_json FROM checkins WHERE date = {ph}", (d,))
    row = cur.fetchone()
    existing_entry = None
    if row and row[0]:
        try:
            existing_entry = json.loads(row[0])
        except Exception:
            existing_entry = None

    merged_entry = merge_checkin_entries(existing_entry, entry)

    c_day = merged_entry.get('cycleDay')
    c_phase = merged_entry.get('phase') or merged_entry.get('cyclePhase', '')
    b_stool = 4 if merged_entry.get('bristol') == 'normal' else (1 if merged_entry.get('bristol') == 'hard' else (7 if merged_entry.get('bristol') == 'liquid' else 0))
    b_score = merged_entry.get('diaphragmBloat', 0)
    m_speed = merged_entry.get('movement', '')
    a_pain = merged_entry.get('abdominalPain', 0)
    s_press = merged_entry.get('splenicPressure', 0)
    dj = json.dumps(merged_entry)

    query = f"""
        INSERT INTO checkins (date, cycle_day, cycle_phase, bristol_stool, bloating_score, motility_speed, abdominal_pain, splenic_pressure, data_json, updated_at)
        VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, CURRENT_TIMESTAMP)
        ON CONFLICT(date) DO UPDATE SET
            cycle_day=excluded.cycle_day,
            cycle_phase=excluded.cycle_phase,
            bristol_stool=excluded.bristol_stool,
            bloating_score=excluded.bloating_score,
            motility_speed=excluded.motility_speed,
            abdominal_pain=excluded.abdominal_pain,
            splenic_pressure=excluded.splenic_pressure,
            data_json=excluded.data_json,
            updated_at=CURRENT_TIMESTAMP
    """
    cur.execute(query, (d, c_day, c_phase, b_stool, b_score, m_speed, a_pain, s_press, dj))
    return True

def save_single_checkin_to_db(entry):
    if not isinstance(entry, dict) or not entry.get('date'):
        return False
    with DB_WRITE_LOCK:
        conn = get_db_connection()
        try:
            is_pg = hasattr(conn, 'status')
            cur = conn.cursor()
            ph = "%s" if is_pg else "?"
            _upsert_checkin_on_cursor(cur, ph, entry)
            conn.commit()
        finally:
            conn.close()
    return True

def init_db():
    try:
        conn = get_db_connection()
        is_pg = hasattr(conn, 'status')
        cur = conn.cursor()
        if is_pg:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS checkins (
                    date VARCHAR(32) PRIMARY KEY,
                    cycle_day INTEGER,
                    cycle_phase TEXT,
                    bristol_stool INTEGER,
                    bloating_score INTEGER,
                    motility_speed TEXT,
                    abdominal_pain INTEGER,
                    splenic_pressure INTEGER,
                    data_json TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS archived_checkins (
                    date VARCHAR(32) PRIMARY KEY,
                    data_json TEXT,
                    archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS app_state (
                    key VARCHAR(64) PRIMARY KEY,
                    value TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            # Safely widen legacy VARCHAR(64) columns so long ACE flush summaries never fail
            try:
                cur.execute("ALTER TABLE checkins ALTER COLUMN cycle_phase TYPE TEXT;")
                cur.execute("ALTER TABLE checkins ALTER COLUMN motility_speed TYPE TEXT;")
            except Exception:
                conn.rollback()
        else:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS checkins (
                    date TEXT PRIMARY KEY,
                    cycle_day INTEGER,
                    cycle_phase TEXT,
                    bristol_stool INTEGER,
                    bloating_score INTEGER,
                    motility_speed TEXT,
                    abdominal_pain INTEGER,
                    splenic_pressure INTEGER,
                    data_json TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS archived_checkins (
                    date TEXT PRIMARY KEY,
                    data_json TEXT,
                    archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS app_state (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
        conn.commit()

        # Purge known expired Sept 7 token if present in DB
        ph = "%s" if is_pg else "?"
        cur.execute(f"DELETE FROM app_state WHERE key = 'oura_token' AND value LIKE {ph}", ("%_0XBPWQQ_157e994c-c580-41eb-a083-869f80917326%",))
        conn.commit()

        # Fast single-transaction seed check: only insert historical seed dates missing from DB
        cur.execute("SELECT date FROM checkins")
        existing_dates = {r[0] for r in cur.fetchall() if r and r[0]}

        for seed_file in [os.path.join(DIRECTORY, "seed_data.json"), os.path.join(DIRECTORY, "emma_backup.json")]:
            if os.path.isfile(seed_file):
                try:
                    with open(seed_file, "r", encoding="utf-8") as f:
                        seed = json.load(f)
                    inserted_count = 0
                    for item in seed.get("logs", []):
                        if isinstance(item, dict) and item.get("date") and item["date"] not in existing_dates:
                            _upsert_checkin_on_cursor(cur, ph, item)
                            existing_dates.add(item["date"])
                            inserted_count += 1
                    for k, v in seed.get("app_states", {}).items():
                        if k == 'oura_token':
                            clean_v = str(v).strip().strip('"').strip("'") if v else ""
                            if not clean_v or clean_v in EXPIRED_OURA_TOKENS:
                                continue
                            cur.execute(f"""
                                INSERT INTO app_state (key, value)
                                VALUES ({ph}, {ph})
                                ON CONFLICT(key) DO NOTHING
                            """, (k, json.dumps(clean_v)))
                        elif k == 'oura_oauth_data':
                            if not v or not isinstance(v, dict) or not v.get('access_token'):
                                continue
                            cur.execute(f"""
                                INSERT INTO app_state (key, value)
                                VALUES ({ph}, {ph})
                                ON CONFLICT(key) DO NOTHING
                            """, (k, json.dumps(v)))
                        else:
                            cur.execute(f"""
                                INSERT INTO app_state (key, value)
                                VALUES ({ph}, {ph})
                                ON CONFLICT(key) DO NOTHING
                            """, (k, v if isinstance(v, str) else json.dumps(v)))
                    conn.commit()
                    print(f"📦 Verified {'PostgreSQL' if is_pg else 'SQLite'} DB ({len(existing_dates)} total records, +{inserted_count} seeded from {os.path.basename(seed_file)})")
                    break
                except Exception as s_err:
                    print(f"⚠️ Seeding notice: {s_err}")

        # Replay any records from local audit ledger file if present (SQLite recovery)
        if not is_pg and os.path.isfile(AUDIT_FILE):
            try:
                with open(AUDIT_FILE, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            try:
                                rec = json.loads(line)
                                if isinstance(rec, dict) and rec.get('date') and rec.get('action') not in ('ARCHIVE', 'RESTORE'):
                                    _upsert_checkin_on_cursor(cur, ph, rec)
                            except Exception:
                                pass
                conn.commit()
            except Exception as a_err:
                print(f"⚠️ Audit log replay notice: {a_err}")

        conn.close()
    except Exception as e:
        print(f"⚠️ DB Init Warning: {e}")

init_db()


PRIMARY_MODEL = "gemini-3.8-flash"
FALLBACK_MODEL = "gemini-3.7-flash"
SECONDARY_FALLBACK_MODEL = "gemini-2.5-flash"

def sanitize_api_key(raw_key):
    if not raw_key:
        return ""
    cleaned = str(raw_key).strip().strip('"').strip("'")
    parts = cleaned.split()
    if parts:
        return parts[0]
    return ""

def get_stored_gemini_key():
    # 1. Environment variable
    if os.environ.get('GEMINI_API_KEY'):
        return sanitize_api_key(os.environ.get('GEMINI_API_KEY'))

    # 2. Check local and user .env files
    env_paths = [
        os.path.join(DATA_DIR, ".env"),
        os.path.join(DIRECTORY, ".env"),
        os.path.expanduser("~/.env")
    ]
    for env_path in env_paths:
        if os.path.isfile(env_path):
            try:
                with open(env_path, 'r', encoding='utf-8') as f:
                    for line in f:
                        line = line.strip()
                        if line.startswith("GEMINI_API_KEY="):
                            val = line.split("=", 1)[1].strip().strip('"').strip("'")
                            if val:
                                return sanitize_api_key(val)
            except Exception:
                pass

    # 3. .gemini_key file
    if os.path.isfile(KEY_FILE):
        try:
            with open(KEY_FILE, 'r', encoding='utf-8') as f:
                return sanitize_api_key(f.read())
        except Exception:
            return ""
    return ""

def call_gemini_api(api_key, payload, model=PRIMARY_MODEL, timeout=25):
    models = [model, FALLBACK_MODEL, SECONDARY_FALLBACK_MODEL]
    # Deduplicate while preserving order
    seen = set()
    unique_models = [m for m in models if not (m in seen or seen.add(m))]

    last_err = None
    for m in unique_models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent?key={api_key}"
        p = json.loads(json.dumps(payload))
        if m == SECONDARY_FALLBACK_MODEL and "generationConfig" in p and "thinkingConfig" in p["generationConfig"]:
            p["generationConfig"].pop("thinkingConfig", None)

        req = urllib.request.Request(
            url,
            data=json.dumps(p).encode('utf-8'),
            headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return m, json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (400, 404):
                print(f"ℹ️ Model {m} returned {e.code}, attempting fallback...")
                continue
            raise
    if last_err:
        raise last_err
    raise RuntimeError("No Gemini model succeeded")

def generate_autonomous_exercise_audit(query, cycle_day, phase, luteal_double=True):
    q = (query or "").lower().strip()
    try:
        c_day = int(cycle_day)
    except Exception:
        c_day = 19
    p = (phase or "luteal").lower()

    is_menstrual = "menstrual" in p or "reset" in p or (1 <= c_day <= 4)
    is_follicular = ("follicular" in p or (5 <= c_day <= 13)) and not is_menstrual
    is_ovulation = "ovulation" in p or (14 <= c_day <= 16)
    is_luteal = ("luteal" in p or c_day >= 17) and not is_menstrual and not is_follicular and not is_ovulation

    is_exhaustion_cardio = any(k in q for k in ["sprint", "crossfit", "spin", "interval", "intense run", "speed"])
    is_reformer = any(k in q for k in ["reformer", "pilates", "mat", "align"])
    is_walk = any(k in q for k in ["walk", "incline", "steps", "stroll", "treadmill"])
    is_strength = any(k in q for k in ["strength", "weight", "lift", "gym", "squat", "deadlift"])
    is_yoga = any(k in q for k in ["yoga", "stretch", "mobility", "breathe", "recovery"])

    clean_name = query.title() if query else "Cycle Movement Session"

    if is_exhaustion_cardio:
        if is_luteal or is_menstrual:
            return {
                "theme": "red",
                "className": clean_name,
                "badge": "Caution: High APD & Sympathetic Risk",
                "durationNote": "Not recommended today — Swap to gentle movement",
                "notes": [
                    f"• Intense cardio triggers splanchnic vasoconstriction, diverting blood away from your colon when progesterone already slows transit (Day {c_day}).",
                    "• Cortisol surge spikes Abdomino-Phrenic Dyssynergia (APD), pushing your diaphragm down and causing severe splenic flexure gas trapping.",
                    "• Recommended Swap: 60 min low-incline restorative walk or gentle reformer flow."
                ],
                "summary": f"Intense cardio diverts mesenteric blood from bowel in Day {c_day} luteal. Swap to extended gentle walking.",
                "tags": ["High Autonomic Load", "APD Trigger", "Swap Recommended"]
            }
        else:
            return {
                "theme": "amber",
                "className": clean_name,
                "badge": "Permitted in Peak Estrogen — Zone Hydration",
                "durationNote": "35–45 mins maximum",
                "notes": [
                    f"• Peak estrogen on Day {c_day} supports muscle power and faster baseline transit.",
                    "• Keep hydration high: drink 400ml water + electrolytes before and immediately after.",
                    "• Stop if you feel diaphragm or left rib tightness."
                ],
                "summary": f"Permitted during high-estrogen Day {c_day}. Hydrate with electrolytes and avoid core strain.",
                "tags": ["Estrogen Boost", "Cardio Tolerated", "Hydration Key"]
            }

    elif is_reformer:
        dur = "60–75 mins (2x Extended Gentle Mode for Luteal)" if (is_luteal and luteal_double) else "45–50 mins"
        return {
            "theme": "green",
            "className": clean_name,
            "badge": "Cycle-Safe & Motility-Boosting ✨",
            "durationNote": dur,
            "notes": [
                f"• Low heart rate (<120 bpm) preserves vital mesenteric blood flow to the colonic mucosa on Day {c_day}.",
                "• Rhythmic carriage glide and pelvic floor alignment ease splenic flexure gas and prevent APD descent.",
                "• Modification: Skip heavy sustained isometric crunches or pikes; focus on spinal articulation and deep diaphragmatic breathing."
            ],
            "summary": f"Reformer aligns pelvic floor and stimulates peristalsis without cortisol spikes. Ideal for Day {c_day}.",
            "tags": ["Pelvic Floor Safe", "APD Friendly", "Transit Supportive"]
        }

    elif is_walk:
        dur = "60–80 mins (2x Extended Colonic Pumping)" if (is_luteal and luteal_double) else "35–45 mins"
        return {
            "theme": "green",
            "className": clean_name,
            "badge": "Prime Motility Trigger ✨",
            "durationNote": dur,
            "notes": [
                f"• Upright gentle ambulation provides continuous mechanical gravity assist to the transverse and descending colon on Day {c_day}.",
                ("• 2x Extended Duration Hack: Longer gentle pacing stimulates lymphatic return without elevating cortisol or triggering sensory magnifications." if (is_luteal and luteal_double) else "• Steady pace keeps vagal parasympathetic tone high."),
                "• Keep incline gentle (1–3%) to avoid lower back or diaphragm tension."
            ],
            "summary": f"Low-intensity walking acts as a natural colonic pump on Day {c_day} with zero gut shock.",
            "tags": ["LISS", "Lymphatic Flow", "Natural Peristalsis"]
        }

    elif is_strength:
        if is_luteal:
            dur = "45–60 mins (Lighter weights, extended rest)" if luteal_double else "30–40 mins"
            return {
                "theme": "amber",
                "className": clean_name,
                "badge": "Safe with Luteal Adjustments",
                "durationNote": dur,
                "notes": [
                    f"• Progesterone relaxes ligaments on Day {c_day}; prioritize controlled 60–70% loads over maximal strain.",
                    "• Strictly avoid the Valsalva maneuver (holding breath while straining) to protect diaphragm from paradoxical descent.",
                    "• Rest 90–120s between sets to prevent sympathetic adrenaline accumulation."
                ],
                "summary": f"Lift with moderate weights and steady nasal breathing. Avoid heavy intra-abdominal pressure on Day {c_day}.",
                "tags": ["Moderate Load", "Breath Control", "Luteal Adjusted"]
            }
        else:
            return {
                "theme": "green",
                "className": clean_name,
                "badge": "Peak Strength Window ✨",
                "durationNote": "45–55 mins",
                "notes": [
                    f"• Day {c_day} estrogen levels maximize neuromuscular recruitment and recovery.",
                    "• Full-body compound movements support metabolic rate and gut transit.",
                    "• Take EAAs post-workout to support muscle recovery without digestive burden."
                ],
                "summary": f"Excellent follicular strength window. Hydrate and support with EAAs.",
                "tags": ["High Capacity", "Neuromuscular Prime", "EAAs Fuel"]
            }

    elif is_yoga:
        dur = "60 mins (2x Restorative Deep Session)" if (is_luteal and luteal_double) else "30 mins"
        return {
            "theme": "green",
            "className": clean_name,
            "badge": "Vagal Reset & Diaphragm Release ✨",
            "durationNote": dur,
            "notes": [
                f"• Restorative poses directly downregulate the phrenic nerve, counteracting APD on Day {c_day}.",
                "• Gentle supine twists and supported bridges release splenic flexure gas bubbles.",
                "• Perfect parasympathetic environment for Linaclotide and Mestinon absorption."
            ],
            "summary": f"Vagal parasympathetic reset that soothes rib pressure and APD on Day {c_day}.",
            "tags": ["Vagal Reset", "APD Relief", "Restorative"]
        }

    else:
        dur = "50–60 mins (2x Gentle Pacing)" if (is_luteal and luteal_double) else "30–40 mins"
        return {
            "theme": "green",
            "className": clean_name,
            "badge": "Cycle-Adapted Movement",
            "durationNote": dur,
            "notes": [
                f"• Tailored for Cycle Day {c_day} ({p.capitalize()} phase).",
                ("• 2x Extended Gentle Protocol applied: Keep intensity conversational to preserve mesenteric blood supply to your bowel." if (is_luteal and luteal_double) else "• Keep movements smooth and listen to abdominal sensation."),
                "• Avoid high-impact jarring motions that trigger diaphragmatic bracing."
            ],
            "summary": f"Gentle movement adapted for Cycle Day {c_day}. Maintain steady hydration and relaxed breathing.",
            "tags": ["Cycle Adapted", "Gut Conscious"]
        }

class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DIRECTORY, **kwargs)

    def end_headers(self):
        self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization')
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        if self.path in ('/health', '/api/health', '/api/storage-health'):
            try:
                conn = get_db_connection()
                is_pg = hasattr(conn, 'status')
                cur = conn.cursor()
                cur.execute("SELECT COUNT(*), MAX(date) FROM checkins")
                cnt, max_d = cur.fetchone()
                conn.close()
                self._send_json(200, {
                    "status": "healthy",
                    "app": "Emma Health Tracker",
                    "version": "1.0.0",
                    "dbBackend": "postgres" if is_pg else "sqlite",
                    "persistentCloud": bool(is_pg),
                    "totalLogs": int(cnt or 0),
                    "latestDate": max_d,
                    "dbError": LAST_DB_ERROR,
                    "timestamp": datetime.datetime.now().isoformat()
                })
            except Exception as h_err:
                self._send_json(200, {
                    "status": "degraded",
                    "dbBackend": "sqlite",
                    "persistentCloud": False,
                    "dbError": str(h_err),
                    "timestamp": datetime.datetime.now().isoformat()
                })
        elif self.path == '/api/get-gemini-status':
            self.handle_get_status()
        elif self.path == '/api/load-data':
            self.handle_load_data()
        elif self.path == '/api/export-backup':
            self.handle_export_backup()
        elif self.path.startswith('/api/oura/daily-data'):
            self.handle_oura_proxy_data()
        elif self.path.startswith('/api/oura/test-connection'):
            self.handle_oura_test_connection()
        else:
            # If Oura redirects to /?code=..., proactively exchange & persist the token server-side
            try:
                parsed_get = urllib.parse.urlparse(self.path)
                if parsed_get.path in ('/', '/index.html') and 'code' in parsed_get.query:
                    q_get = urllib.parse.parse_qs(parsed_get.query)
                    code_val = q_get.get('code', [None])[0]
                    if code_val:
                        host_hdr = self.headers.get('Host', '')
                        redir = f"http://{host_hdr}/" if ('localhost' in host_hdr or '127.0.0.1' in host_hdr) else 'https://emma-health.onrender.com/'
                        self._exchange_oura_code_internal(code_val, redir)
            except Exception as get_oauth_err:
                print(f"⚠️ Proactive GET OAuth exchange note: {get_oauth_err}")
            super().do_GET()

    def do_POST(self):
        if self.path == '/api/save-checkin':
            self.handle_save_checkin()
        elif self.path == '/api/delete-checkin':
            self.handle_delete_checkin()
        elif self.path == '/api/restore-archived-checkin':
            self.handle_restore_archived_checkin()
        elif self.path == '/api/sync-data':
            self.handle_sync_data()
        elif self.path == '/api/oura/exchange-token':
            self.handle_oura_exchange_token()
        elif self.path == '/api/oura/save-token':
            self.handle_oura_save_token()
        elif self.path == '/api/restore-backup':
            self.handle_restore_backup()
        elif self.path == '/api/gemini-audit':
            self.handle_gemini_audit()
        elif self.path == '/api/test-gemini-key':
            self.handle_test_key()
        elif self.path == '/api/save-gemini-key':
            self.handle_save_key()
        elif self.path == '/api/get-gemini-status':
            self.handle_get_status()
        elif self.path == '/api/polish-note':
            self.handle_polish_note()
        elif self.path == '/api/gemini-exercise-audit':
            self.handle_gemini_exercise_audit()
        else:
            self.send_error(404, "Endpoint not found")

    def handle_save_checkin(self):
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            raw_body = self.rfile.read(content_length).decode('utf-8')
            entry = json.loads(raw_body) if raw_body else {}
            d = entry.get('date')
            if not d:
                self._send_json(400, {"ok": False, "error": "Missing date parameter"})
                return

            # 1. Immediately append to the indestructible append-only audit ledger
            append_to_audit_ledger(entry)

            # 2. Persist to database (Postgres or SQLite)
            save_single_checkin_to_db(entry)

            # 3. Update cumulative disk snapshots (emma_backup.json and seed_data.json)
            self._update_disk_snapshots()

            now_iso = datetime.datetime.now().isoformat()
            self._send_json(200, {
                "ok": True,
                "message": f"Check-in for {d} permanently recorded",
                "date": d,
                "timestamp": now_iso
            })
        except Exception as e:
            self._send_json(500, {"ok": False, "error": str(e)})

    def handle_delete_checkin(self):
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            raw_body = self.rfile.read(content_length).decode('utf-8')
            payload = json.loads(raw_body) if raw_body else {}
            d = payload.get('date')
            if not d:
                self._send_json(400, {"ok": False, "error": "Missing date parameter"})
                return

            conn = get_db_connection()
            is_pg = hasattr(conn, 'status')
            cur = conn.cursor()
            ph = "%s" if is_pg else "?"

            # 1. Fetch existing record before soft-archiving (Zero Data Loss)
            cur.execute(f"SELECT data_json FROM checkins WHERE date = {ph}", (d,))
            row = cur.fetchone()
            if row and row[0]:
                dj = row[0]
                if is_pg:
                    cur.execute(f"""
                        INSERT INTO archived_checkins (date, data_json, archived_at)
                        VALUES ({ph}, {ph}, CURRENT_TIMESTAMP)
                        ON CONFLICT(date) DO UPDATE SET data_json=excluded.data_json, archived_at=CURRENT_TIMESTAMP
                    """, (d, dj))
                else:
                    cur.execute(f"""
                        INSERT INTO archived_checkins (date, data_json, archived_at)
                        VALUES ({ph}, {ph}, CURRENT_TIMESTAMP)
                        ON CONFLICT(date) DO UPDATE SET data_json=excluded.data_json, archived_at=CURRENT_TIMESTAMP
                    """, (d, dj))

            cur.execute(f"DELETE FROM checkins WHERE date = {ph}", (d,))
            conn.commit()
            conn.close()

            # Record in append-only audit ledger
            append_to_audit_ledger({
                "action": "ARCHIVE",
                "date": d,
                "data_json": row[0] if (row and row[0]) else None,
                "timestamp": datetime.datetime.now().isoformat()
            })

            # Update snapshots so emma_backup.json and seed_data.json stay synchronized
            self._update_disk_snapshots()

            self._send_json(200, {
                "ok": True,
                "message": f"Check-in for {d} safely archived to vault (never deleted)",
                "date": d
            })
        except Exception as e:
            self._send_json(500, {"ok": False, "error": str(e)})

    def handle_restore_archived_checkin(self):
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            raw_body = self.rfile.read(content_length).decode('utf-8')
            payload = json.loads(raw_body) if raw_body else {}
            d = payload.get('date')
            if not d:
                self._send_json(400, {"ok": False, "error": "Missing date parameter"})
                return

            conn = get_db_connection()
            is_pg = hasattr(conn, 'status')
            cur = conn.cursor()
            ph = "%s" if is_pg else "?"
            cur.execute(f"SELECT data_json FROM archived_checkins WHERE date = {ph}", (d,))
            row = cur.fetchone()
            if not row or not row[0]:
                conn.close()
                self._send_json(404, {"ok": False, "error": f"No archived entry found for {d}"})
                return

            dj = row[0]
            entry = json.loads(dj)

            # Remove from archive and restore to active checkins
            cur.execute(f"DELETE FROM archived_checkins WHERE date = {ph}", (d,))
            conn.commit()
            conn.close()

            save_single_checkin_to_db(entry)
            append_to_audit_ledger({
                "action": "RESTORE",
                "date": d,
                "timestamp": datetime.datetime.now().isoformat()
            })
            self._update_disk_snapshots()

            self._send_json(200, {
                "ok": True,
                "message": f"Check-in for {d} successfully restored from vault",
                "entry": entry
            })
        except Exception as e:
            self._send_json(500, {"ok": False, "error": str(e)})

    def handle_load_data(self):
        try:
            conn = get_db_connection()
            is_pg = hasattr(conn, 'status')
            cur = conn.cursor()
            cur.execute("SELECT data_json FROM checkins ORDER BY date DESC")
            rows = cur.fetchall()
            logs = []
            for (dj,) in rows:
                try:
                    logs.append(json.loads(dj))
                except Exception:
                    pass

            cur.execute("SELECT key, value FROM app_state")
            state_rows = cur.fetchall()
            conn.close()

            app_states = {}
            for k, v in state_rows:
                try:
                    app_states[k] = json.loads(v)
                except Exception:
                    app_states[k] = v

            # If DB is empty, check if emma_backup.json exists on disk
            if not logs and os.path.isfile(BACKUP_FILE):
                try:
                    with open(BACKUP_FILE, 'r', encoding='utf-8') as f:
                        bk = json.load(f)
                        logs = bk.get('logs', [])
                        app_states = bk.get('app_states', {})
                except Exception:
                    pass

            oura_token = app_states.get('oura_token')
            if isinstance(oura_token, str):
                oura_token = oura_token.strip().strip('"').strip("'")
            if not oura_token or oura_token in EXPIRED_OURA_TOKENS:
                oura_token = ''
                if isinstance(app_states.get('oura_oauth_data'), dict):
                    cand = str(app_states.get('oura_oauth_data', {}).get('access_token', '')).strip()
                    if cand and cand not in EXPIRED_OURA_TOKENS:
                        oura_token = cand

            self._send_json(200, {
                "ok": True,
                "dbBackend": "postgres" if is_pg else "sqlite",
                "persistentCloud": bool(is_pg),
                "dbError": LAST_DB_ERROR,
                "logs": logs,
                "chronoTrial": app_states.get('chrono_trial'),
                "specialistTracking": app_states.get('specialist_tracking'),
                "foodDiary": app_states.get('food_diary'),
                "ouraToken": oura_token or '',
                "ouraOauthData": app_states.get('oura_oauth_data'),
                "count": len(logs)
            })
        except Exception as e:
            self._send_json(500, {"ok": False, "error": str(e)})

    def handle_sync_data(self):
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            raw_body = self.rfile.read(content_length).decode('utf-8')
            payload = json.loads(raw_body) if raw_body else {}

            logs = payload.get('logs', [])
            chrono_trial = payload.get('chronoTrial')
            specialist_tracking = payload.get('specialistTracking')
            food_diary = payload.get('foodDiary')
            oura_token = payload.get('ouraToken')

            # 1 & 2. Atomically upsert all incoming logs + app state in a single transaction
            with DB_WRITE_LOCK:
                conn = get_db_connection()
                try:
                    is_pg = hasattr(conn, 'status')
                    cur = conn.cursor()
                    ph = "%s" if is_pg else "?"

                    for log in logs:
                        if isinstance(log, dict) and log.get('date'):
                            _upsert_checkin_on_cursor(cur, ph, log)

                    if chrono_trial is not None:
                        cur.execute(f"""
                            INSERT INTO app_state (key, value, updated_at)
                            VALUES ({ph}, {ph}, CURRENT_TIMESTAMP)
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP
                        """, ('chrono_trial', json.dumps(chrono_trial)))

                    if specialist_tracking is not None:
                        cur.execute(f"""
                            INSERT INTO app_state (key, value, updated_at)
                            VALUES ({ph}, {ph}, CURRENT_TIMESTAMP)
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP
                        """, ('specialist_tracking', json.dumps(specialist_tracking)))

                    if food_diary is not None:
                        cur.execute(f"""
                            INSERT INTO app_state (key, value, updated_at)
                            VALUES ({ph}, {ph}, CURRENT_TIMESTAMP)
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP
                        """, ('food_diary', json.dumps(food_diary)))

                    # Only seed oura_token if DB has NO token yet and incoming token is valid
                    if oura_token and isinstance(oura_token, str):
                        clean_t = oura_token.strip().strip('"').strip("'")
                        if clean_t and clean_t not in EXPIRED_OURA_TOKENS:
                            cur.execute(f"""
                                INSERT INTO app_state (key, value, updated_at)
                                VALUES ({ph}, {ph}, CURRENT_TIMESTAMP)
                                ON CONFLICT(key) DO NOTHING
                            """, ('oura_token', json.dumps(clean_t)))

                    conn.commit()
                finally:
                    conn.close()

            # 3. Persist complete cumulative database contents to disk snapshots
            self._update_disk_snapshots()

            now_iso = datetime.datetime.now().isoformat()
            self._send_json(200, {
                "ok": True,
                "message": "Data safely persisted to database & cumulative disk snapshot",
                "timestamp": now_iso,
                "count": len(logs)
            })
        except Exception as e:
            self._send_json(500, {"ok": False, "error": str(e)})

    def _update_disk_snapshots(self):
        try:
            conn = get_db_connection()
            is_pg = hasattr(conn, 'status')
            cur = conn.cursor()
            cur.execute("SELECT data_json FROM checkins ORDER BY date DESC")
            db_logs = []
            for (dj,) in cur.fetchall():
                try:
                    db_logs.append(json.loads(dj))
                except Exception:
                    pass
            cur.execute("SELECT key, value FROM app_state")
            app_states = {}
            for k, v in cur.fetchall():
                try:
                    app_states[k] = json.loads(v)
                except Exception:
                    app_states[k] = v
            conn.close()

            # Merge with existing disk records to guarantee zero data loss
            disk_logs = []
            if os.path.isfile(BACKUP_FILE):
                try:
                    with open(BACKUP_FILE, 'r', encoding='utf-8') as f:
                        bk = json.load(f)
                        disk_logs = bk.get('logs', [])
                except Exception:
                    pass

            by_date = {}
            for l in disk_logs:
                if isinstance(l, dict) and l.get('date'):
                    by_date[l['date']] = l
            for l in db_logs:
                if isinstance(l, dict) and l.get('date'):
                    d = l['date']
                    by_date[d] = merge_checkin_entries(by_date.get(d), l)

            all_logs = sorted(by_date.values(), key=lambda x: x.get('date', ''), reverse=True)

            now_iso = datetime.datetime.now().isoformat()
            backup_dict = {
                "version": "2.0",
                "last_synced": now_iso,
                "total_logs": len(all_logs),
                "logs": all_logs,
                "app_states": app_states
            }

            for target in [BACKUP_FILE, os.path.join(DIRECTORY, "seed_data.json")]:
                try:
                    tmp = target + ".tmp"
                    with open(tmp, 'w', encoding='utf-8') as f:
                        json.dump(backup_dict, f, indent=2)
                    os.replace(tmp, target)
                except Exception:
                    pass
        except Exception as e:
            print(f"⚠️ Snapshot write warning: {e}")

    def handle_export_backup(self):
        try:
            conn = get_db_connection()
            is_pg = hasattr(conn, 'status')
            cur = conn.cursor()
            cur.execute("SELECT data_json FROM checkins ORDER BY date DESC")
            logs = [json.loads(r[0]) for r in cur.fetchall()]
            cur.execute("SELECT key, value FROM app_state")
            app_states = {}
            for r in cur.fetchall():
                try:
                    app_states[r[0]] = json.loads(r[1])
                except Exception:
                    app_states[r[0]] = r[1]
            conn.close()

            today_str = datetime.date.today().isoformat()
            filename = f"emma_health_backup_{today_str}.json"
            content = json.dumps({
                "backup_date": datetime.datetime.now().isoformat(),
                "patient": "Emma Butler",
                "total_entries": len(logs),
                "logs": logs,
                "app_states": app_states
            }, indent=2).encode('utf-8')

            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        except Exception as e:
            self._send_json(500, {"ok": False, "error": str(e)})

    def handle_restore_backup(self):
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            raw_body = self.rfile.read(content_length).decode('utf-8')
            payload = json.loads(raw_body) if raw_body else {}

            logs = payload.get('logs', [])
            app_states = payload.get('app_states', {})

            conn = get_db_connection()
            cur = conn.cursor()
            for log in logs:
                if not isinstance(log, dict) or not log.get('date'):
                    continue
                d = log.get('date')
                c_day = log.get('cycleDay')
                c_phase = log.get('cyclePhase', '')
                b_stool = log.get('bristolStool')
                b_score = log.get('bloatingScore')
                m_speed = log.get('motilitySpeed', '')
                a_pain = log.get('abdominalPain')
                s_press = log.get('splenicPressure')
                dj = json.dumps(log)
                cur.execute("""
                    INSERT INTO checkins (date, cycle_day, cycle_phase, bristol_stool, bloating_score, motility_speed, abdominal_pain, splenic_pressure, data_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(date) DO UPDATE SET
                        cycle_day=excluded.cycle_day,
                        cycle_phase=excluded.cycle_phase,
                        bristol_stool=excluded.bristol_stool,
                        bloating_score=excluded.bloating_score,
                        motility_speed=excluded.motility_speed,
                        abdominal_pain=excluded.abdominal_pain,
                        splenic_pressure=excluded.splenic_pressure,
                        data_json=excluded.data_json,
                        updated_at=CURRENT_TIMESTAMP
                """, (d, c_day, c_phase, b_stool, b_score, m_speed, a_pain, s_press, dj))

            for k, v in app_states.items():
                cur.execute("""
                    INSERT INTO app_state (key, value, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP
                """, (k, json.dumps(v)))

            conn.commit()
            conn.close()

            self._send_json(200, {"ok": True, "message": f"Successfully restored {len(logs)} logs to database."})
        except Exception as e:
            self._send_json(500, {"ok": False, "error": str(e)})

    def _exchange_oura_code_internal(self, code, redirect_uri='https://emma-health.onrender.com/'):
        if not code:
            return None, "Missing authorization code from Oura"
        if code in LAST_EXCHANGED_OURA_CODES:
            return LAST_EXCHANGED_OURA_CODES[code], None

        post_params = {
            'grant_type': 'authorization_code',
            'code': code,
            'redirect_uri': redirect_uri,
            'client_id': OURA_CLIENT_ID,
            'client_secret': OURA_CLIENT_SECRET
        }
        encoded_data = urllib.parse.urlencode(post_params).encode('utf-8')

        req = urllib.request.Request(
            'https://api.ouraring.com/oauth/token',
            data=encoded_data,
            headers={
                'Content-Type': 'application/x-www-form-urlencoded',
                'User-Agent': 'EmmaHealthTracker/1.0'
            }
        )

        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                res_body = resp.read().decode('utf-8')
                token_data = json.loads(res_body)
        except urllib.error.HTTPError as he:
            err_content = he.read().decode('utf-8', errors='ignore')
            print(f"⚠️ Oura token exchange HTTP error {he.code}: {err_content}")
            return None, f"Oura token exchange failed ({he.code}): {err_content}"
        except Exception as ex:
            return None, f"Oura token exchange error: {str(ex)}"

        access_token = token_data.get('access_token')
        if not access_token:
            return None, "No access_token returned in Oura response"

        LAST_EXCHANGED_OURA_CODES[code] = token_data

        # Save in database
        conn = get_db_connection()
        is_pg = hasattr(conn, 'status')
        ph = "%s" if is_pg else "?"
        cur = conn.cursor()
        cur.execute(f"""
            INSERT INTO app_state (key, value, updated_at)
            VALUES ({ph}, {ph}, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP
        """, ('oura_token', json.dumps(access_token)))
        cur.execute(f"""
            INSERT INTO app_state (key, value, updated_at)
            VALUES ({ph}, {ph}, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP
        """, ('oura_oauth_data', json.dumps(token_data)))
        conn.commit()
        conn.close()

        self._update_disk_snapshots()
        return token_data, None

    def handle_oura_exchange_token(self):
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            raw_body = self.rfile.read(content_length).decode('utf-8')
            payload = json.loads(raw_body) if raw_body else {}
            code = payload.get('code')
            redirect_uri = payload.get('redirect_uri') or 'https://emma-health.onrender.com/'

            if not code:
                self._send_json(400, {"ok": False, "error": "Missing authorization code from Oura"})
                return

            token_data, err_msg = self._exchange_oura_code_internal(code, redirect_uri)
            if not token_data:
                self._send_json(400, {"ok": False, "error": err_msg or "Oura token exchange failed"})
                return

            access_token = token_data.get('access_token')
            self._send_json(200, {
                "ok": True,
                "access_token": access_token,
                "token_type": token_data.get('token_type', 'bearer'),
                "expires_in": token_data.get('expires_in'),
                "message": "Oura Ring successfully connected and authorized!"
            })
        except Exception as e:
            print(f"⚠️ Oura token exchange error: {e}")
            self._send_json(500, {"ok": False, "error": str(e)})

    def _refresh_oura_token(self, refresh_token):
        if not refresh_token or str(refresh_token).strip() in EXPIRED_OURA_TOKENS:
            return None
        with OURA_REFRESH_LOCK:
            # First check if a concurrent request just rotated the refresh token in DB
            try:
                conn_chk = get_db_connection()
                cur_chk = conn_chk.cursor()
                cur_chk.execute("SELECT value FROM app_state WHERE key = 'oura_oauth_data'")
                row_chk = cur_chk.fetchone()
                conn_chk.close()
                if row_chk and row_chk[0]:
                    latest_oauth = json.loads(row_chk[0])
                    if isinstance(latest_oauth, dict):
                        latest_rt = str(latest_oauth.get('refresh_token', '')).strip()
                        latest_at = str(latest_oauth.get('access_token', '')).strip()
                        if latest_rt and latest_rt != str(refresh_token).strip() and latest_at and latest_at not in EXPIRED_OURA_TOKENS:
                            return latest_at
                        if latest_rt:
                            refresh_token = latest_rt
            except Exception:
                pass

            try:
                post_params = {
                    'grant_type': 'refresh_token',
                    'refresh_token': str(refresh_token).strip(),
                    'client_id': OURA_CLIENT_ID,
                    'client_secret': OURA_CLIENT_SECRET
                }
                encoded_data = urllib.parse.urlencode(post_params).encode('utf-8')
                req = urllib.request.Request(
                    'https://api.ouraring.com/oauth/token',
                    data=encoded_data,
                    headers={
                        'Content-Type': 'application/x-www-form-urlencoded',
                        'User-Agent': 'EmmaHealthTracker/1.0'
                    }
                )
                with urllib.request.urlopen(req, timeout=15) as resp:
                    token_data = json.loads(resp.read().decode('utf-8'))
                    new_access_token = token_data.get('access_token')
                    if new_access_token:
                        if not token_data.get('refresh_token'):
                            token_data['refresh_token'] = refresh_token
                        conn = get_db_connection()
                        is_pg = hasattr(conn, 'status')
                        ph = "%s" if is_pg else "?"
                        cur = conn.cursor()
                        cur.execute(f"""
                            INSERT INTO app_state (key, value, updated_at)
                            VALUES ({ph}, {ph}, CURRENT_TIMESTAMP)
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP
                        """, ('oura_token', json.dumps(new_access_token)))
                        cur.execute(f"""
                            INSERT INTO app_state (key, value, updated_at)
                            VALUES ({ph}, {ph}, CURRENT_TIMESTAMP)
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP
                        """, ('oura_oauth_data', json.dumps(token_data)))
                        conn.commit()
                        conn.close()
                        self._update_disk_snapshots()
                        print("🟢 Oura access token auto-refreshed and persisted to DB.")
                        return new_access_token
            except Exception as e:
                print(f"⚠️ Oura token auto-refresh error: {e}")
        return None

    def _resolve_oura_credentials(self, prefer_header=False):
        req_token = None
        auth_header = self.headers.get('Authorization', '')
        if auth_header.startswith('Bearer '):
            cand = auth_header.split(' ', 1)[1].strip().strip('"').strip("'")
            if cand and cand not in EXPIRED_OURA_TOKENS:
                req_token = cand

        parsed_url = urllib.parse.urlparse(self.path)
        q_params = urllib.parse.parse_qs(parsed_url.query)
        if not req_token and 'token' in q_params:
            cand = q_params['token'][0].strip().strip('"').strip("'")
            if cand and cand not in EXPIRED_OURA_TOKENS:
                req_token = cand

        db_token = None
        oauth_access_token = None
        refresh_token = None
        try:
            conn = get_db_connection()
            is_pg = hasattr(conn, 'status')
            cur = conn.cursor()
            cur.execute("SELECT key, value FROM app_state WHERE key IN ('oura_token', 'oura_oauth_data')")
            rows = cur.fetchall()
            conn.close()
            for k, raw_val in rows:
                if not raw_val:
                    continue
                try:
                    parsed = json.loads(raw_val)
                    if k == 'oura_token' and isinstance(parsed, str):
                        cand = parsed.strip().strip('"').strip("'")
                        if cand and cand not in EXPIRED_OURA_TOKENS:
                            db_token = cand
                    elif k == 'oura_oauth_data' and isinstance(parsed, dict):
                        if parsed.get('access_token'):
                            cand = str(parsed['access_token']).strip().strip('"').strip("'")
                            if cand and cand not in EXPIRED_OURA_TOKENS:
                                oauth_access_token = cand
                        if parsed.get('refresh_token'):
                            r_cand = str(parsed['refresh_token']).strip().strip('"').strip("'")
                            if r_cand and r_cand not in EXPIRED_OURA_TOKENS:
                                refresh_token = r_cand
                except Exception:
                    if k == 'oura_token' and isinstance(raw_val, str):
                        cand = raw_val.strip().strip('"').strip("'")
                        if cand and cand not in EXPIRED_OURA_TOKENS:
                            db_token = cand
        except Exception as db_err:
            print(f"⚠️ DB token lookup warning: {db_err}")

        best_db_token = oauth_access_token or db_token
        if prefer_header:
            chosen_token = req_token or best_db_token
        else:
            chosen_token = best_db_token or req_token

        return chosen_token, refresh_token, q_params

    def _clear_expired_oura_token(self, bad_token):
        if bad_token:
            EXPIRED_OURA_TOKENS.add(bad_token)
        try:
            conn = get_db_connection()
            is_pg = hasattr(conn, 'status')
            ph = "%s" if is_pg else "?"
            cur = conn.cursor()
            cur.execute(f"DELETE FROM app_state WHERE key = 'oura_token'")
            conn.commit()
            conn.close()
            self._update_disk_snapshots()
        except Exception as e:
            print(f"⚠️ Could not clear expired token: {e}")

    def handle_oura_save_token(self):
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            raw_body = self.rfile.read(content_length).decode('utf-8')
            payload = json.loads(raw_body) if raw_body else {}
            token = payload.get('token')
            explicit_disconnect = bool(payload.get('disconnect'))

            conn = get_db_connection()
            is_pg = hasattr(conn, 'status')
            ph = "%s" if is_pg else "?"
            cur = conn.cursor()

            if explicit_disconnect:
                cur.execute("DELETE FROM app_state WHERE key IN ('oura_token', 'oura_oauth_data')")
                conn.commit()
                conn.close()
                self._update_disk_snapshots()
                self._send_json(200, {"ok": True, "message": "Oura token disconnected"})
                return

            if not token or not isinstance(token, str) or not token.strip() or token.strip().strip('"').strip("'") in EXPIRED_OURA_TOKENS:
                conn.close()
                # Never allow a stale cached browser tab sending an empty/expired token to wipe active OAuth credentials!
                self._send_json(200, {"ok": True, "ignored": True, "message": "Ignored empty/expired token to protect active Oura session"})
                return

            clean_token = token.strip().strip('"').strip("'")
            cur.execute(f"""
                INSERT INTO app_state (key, value, updated_at)
                VALUES ({ph}, {ph}, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP
            """, ('oura_token', json.dumps(clean_token)))
            conn.commit()
            conn.close()

            self._update_disk_snapshots()

            self._send_json(200, {
                "ok": True,
                "message": "Oura token permanently backed up to cloud database"
            })
        except Exception as e:
            self._send_json(500, {"ok": False, "error": str(e)})

    def handle_oura_test_connection(self):
        try:
            token, refresh_token, _ = self._resolve_oura_credentials(prefer_header=True)
            if not token and refresh_token:
                token = self._refresh_oura_token(refresh_token)

            if not token:
                self._send_json(200, {
                    "ok": False,
                    "connected": False,
                    "auth_expired": True,
                    "error": "Oura Ring session expired or not connected. Please tap '1-Tap Authorize with Oura' above to connect your ring."
                })
                return

            url = "https://api.ouraring.com/v2/usercollection/personal_info"
            req = urllib.request.Request(
                url,
                headers={
                    'Authorization': f'Bearer {token}',
                    'User-Agent': 'EmmaHealthTracker/1.0'
                }
            )

            try:
                with urllib.request.urlopen(req, timeout=12) as resp:
                    data = json.loads(resp.read().decode('utf-8'))
                    self._send_json(200, {
                        "ok": True,
                        "connected": True,
                        "token": token,
                        "email": data.get('email', ''),
                        "age": data.get('age'),
                        "biological_sex": data.get('biological_sex', 'female'),
                        "message": "🟢 Oura Ring Cloud API connection verified! Ready for tonight's sleep tracking."
                    })
                    return
            except urllib.error.HTTPError as he:
                if he.code == 401:
                    if refresh_token:
                        new_token = self._refresh_oura_token(refresh_token)
                        if new_token:
                            self._send_json(200, {
                                "ok": True,
                                "connected": True,
                                "token": new_token,
                                "refreshed": True,
                                "message": "🟢 Oura token refreshed and verified active! Ready for tonight."
                            })
                            return
                    self._clear_expired_oura_token(token)
                    self._send_json(200, {
                        "ok": False,
                        "connected": False,
                        "auth_expired": True,
                        "error": "Your 30-day Oura Ring security session expired (401). Please tap the purple '1-Tap Authorize with Oura' button above to reconnect."
                    })
                    return
                self._send_json(200, {
                    "ok": False,
                    "connected": False,
                    "error": f"Oura API returned error ({he.code}). Please re-authorize with 1-Tap."
                })
            except Exception as ex:
                self._send_json(200, {
                    "ok": False,
                    "connected": False,
                    "error": f"Oura test connection error: {str(ex)}"
                })
        except Exception as e:
            self._send_json(500, {"ok": False, "error": str(e)})

    def handle_oura_proxy_data(self):
        try:
            token, refresh_token, q_params = self._resolve_oura_credentials(prefer_header=False)
            if not token and refresh_token:
                token = self._refresh_oura_token(refresh_token)

            if not token:
                self._send_json(200, {
                    "ok": False,
                    "auth_expired": True,
                    "error": "Oura Ring session expired or not connected. Please tap '1-Tap Authorize with Oura' to reconnect."
                })
                return

            # 2. Date range calculation (default: last 75 days so no gap is ever missed)
            today = datetime.date.today()
            default_start = (today - datetime.timedelta(days=75)).isoformat()
            default_end = (today + datetime.timedelta(days=1)).isoformat()

            start_date = q_params.get('start_date', [default_start])[0]
            end_date = q_params.get('end_date', [default_end])[0]

            auth_failed_401 = False

            def fetch_oura_collection(collection_name):
                nonlocal token, refresh_token, auth_failed_401
                if auth_failed_401:
                    return []
                url = f"https://api.ouraring.com/v2/usercollection/{collection_name}?start_date={start_date}&end_date={end_date}"
                req = urllib.request.Request(
                    url,
                    headers={
                        'Authorization': f'Bearer {token}',
                        'User-Agent': 'EmmaHealthTracker/1.0'
                    }
                )
                try:
                    with urllib.request.urlopen(req, timeout=15) as resp:
                        res_json = json.loads(resp.read().decode('utf-8'))
                        return res_json.get('data', [])
                except urllib.error.HTTPError as he:
                    if he.code == 401:
                        if refresh_token:
                            new_t = self._refresh_oura_token(refresh_token)
                            if new_t:
                                token = new_t
                                retry_req = urllib.request.Request(
                                    url,
                                    headers={
                                        'Authorization': f'Bearer {token}',
                                        'User-Agent': 'EmmaHealthTracker/1.0'
                                    }
                                )
                                try:
                                    with urllib.request.urlopen(retry_req, timeout=15) as retry_resp:
                                        retry_json = json.loads(retry_resp.read().decode('utf-8'))
                                        return retry_json.get('data', [])
                                except Exception:
                                    pass
                        auth_failed_401 = True
                        self._clear_expired_oura_token(token)
                    print(f"⚠️ Oura API collection '{collection_name}' returned HTTP {he.code}")
                    return []
                except Exception as ex:
                    print(f"⚠️ Oura API collection '{collection_name}' error: {ex}")
                    return []

            daily_sleep = fetch_oura_collection('daily_sleep')
            daily_readiness = fetch_oura_collection('daily_readiness')
            sleep_sessions = fetch_oura_collection('sleep')
            daily_activity = fetch_oura_collection('daily_activity')

            if auth_failed_401:
                self._send_json(200, {
                    "ok": False,
                    "auth_expired": True,
                    "error": "Your 30-day Oura Ring security session expired (401). Please tap '1-Tap Authorize with Oura' to reconnect."
                })
                return

            # Aggregate by day
            days = {}
            for item in daily_sleep:
                d = item.get('day')
                if d:
                    if d not in days:
                        days[d] = {"date": d}
                    days[d]["sleep_score"] = item.get('score')
                    days[d]["sleep_contributors"] = item.get('contributors', {})

            for item in daily_readiness:
                d = item.get('day')
                if d:
                    if d not in days:
                        days[d] = {"date": d}
                    days[d]["readiness_score"] = item.get('score')
                    days[d]["temperature_deviation"] = item.get('temperature_deviation')
                    days[d]["temperature_trend_deviation"] = item.get('temperature_trend_deviation')
                    days[d]["readiness_contributors"] = item.get('contributors', {})

            for item in sleep_sessions:
                d = item.get('day')
                if d:
                    if d not in days:
                        days[d] = {"date": d}
                    duration = item.get('total_sleep_duration') or item.get('time_in_bed') or 0
                    # Prefer the primary nocturnal sleep session over short daytime naps
                    if 'total_duration' not in days[d] or duration > days[d].get('total_duration', 0) or item.get('type') == 'long_sleep':
                        days[d]["rhr"] = item.get('lowest_heart_rate') or item.get('average_heart_rate')
                        days[d]["hrv"] = item.get('average_hrv')
                        days[d]["bedtime_start"] = item.get('bedtime_start')
                        days[d]["bedtime_end"] = item.get('bedtime_end')
                        days[d]["total_duration"] = duration

            for item in daily_activity:
                d = item.get('day')
                if d:
                    if d not in days:
                        days[d] = {"date": d}
                    days[d]["steps"] = item.get('steps')
                    days[d]["active_calories"] = item.get('active_calories')

            # Server-side persistence: enrich existing check-in records AND create new Oura-synced days in DB immediately
            if days:
                try:
                    conn = get_db_connection()
                    is_pg = hasattr(conn, 'status')
                    ph = "%s" if is_pg else "?"
                    cur = conn.cursor()
                    if token and token not in EXPIRED_OURA_TOKENS:
                        cur.execute(f"""
                            INSERT INTO app_state (key, value, updated_at)
                            VALUES ({ph}, {ph}, CURRENT_TIMESTAMP)
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP
                        """, ('oura_token', json.dumps(token)))
                        conn.commit()
                    cur.execute("SELECT date FROM checkins")
                    existing_dates = {r[0] for r in cur.fetchall()}
                    conn.close()
                    updated_any = False
                    for d_str, d_obj in sorted(days.items()):
                        has_vitals = any(
                            d_obj.get(k) is not None
                            for k in ("sleep_score", "rhr", "hrv", "temperature_deviation", "readiness_score")
                        )
                        if not has_vitals:
                            continue
                        if d_str in existing_dates:
                            patch = {"date": d_str}
                        else:
                            c_info = compute_cycle_info_for_date(d_str)
                            patch = {
                                "id": d_str,
                                "date": d_str,
                                "displayDate": c_info["displayDate"],
                                "month": c_info["month"],
                                "cycleDay": c_info["cycleDay"],
                                "phase": c_info["phase"],
                                "phaseLabel": c_info["phaseLabel"],
                                "diaphragmBloat": 0,
                                "notes": ""
                            }
                        if d_obj.get("sleep_score") is not None:
                            patch["ouraSleep"] = d_obj["sleep_score"]
                            patch["sleepScore"] = d_obj["sleep_score"]
                        if d_obj.get("rhr") is not None:
                            patch["ouraRhr"] = d_obj["rhr"]
                            patch["rhr"] = d_obj["rhr"]
                        if d_obj.get("hrv") is not None:
                            patch["ouraHrv"] = d_obj["hrv"]
                            patch["hrv"] = d_obj["hrv"]
                        if d_obj.get("temperature_deviation") is not None:
                            patch["ouraTempDev"] = d_obj["temperature_deviation"]
                        if d_obj.get("readiness_score") is not None:
                            patch["readinessScore"] = d_obj["readiness_score"]
                        save_single_checkin_to_db(patch)
                        updated_any = True
                    if updated_any:
                        self._update_disk_snapshots()
                except Exception as persist_err:
                    print(f"⚠️ Server-side Oura enrichment warning: {persist_err}")

            self._send_json(200, {
                "ok": True,
                "token": token,
                "count": len(days),
                "start_date": start_date,
                "end_date": end_date,
                "days": days,
                "daily_sleep": daily_sleep,
                "daily_readiness": daily_readiness,
                "sleep_sessions": sleep_sessions
            })
        except Exception as e:
            print(f"⚠️ Oura proxy error: {e}")
            self._send_json(500, {"ok": False, "error": str(e)})

    def handle_get_status(self):
        stored_key = get_stored_gemini_key()
        has_key = bool(stored_key)
        masked_key = ""
        if has_key:
            masked_key = stored_key[:6] + "..." + stored_key[-4:] if len(stored_key) > 10 else "***"
        self._send_json(200, {
            "hasKey": has_key,
            "maskedKey": masked_key,
            "model": "gemini-3.8-flash (high reasoning)"
        })

    def handle_test_key(self):
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            raw_body = self.rfile.read(content_length).decode('utf-8')
            payload = json.loads(raw_body) if raw_body else {}
            api_key = sanitize_api_key(payload.get('apiKey')) or get_stored_gemini_key()
            if not api_key:
                self._send_json(400, {"ok": False, "error": "No API key provided"})
                return

            # Test call to Google Gemini 3.8 Flash (High Reasoning)
            test_payload = {
                "contents": [{"parts": [{"text": "Hello, respond with OK"}]}],
                "generationConfig": {
                    "thinkingConfig": {
                        "thinkingBudget": 1024
                    }
                }
            }
            try:
                used_model, _ = call_gemini_api(api_key, test_payload, PRIMARY_MODEL, timeout=12)
                self._send_json(200, {
                    "ok": True,
                    "message": f"Gemini 3.8 Flash verified successfully ({used_model})!",
                    "model": used_model
                })
            except urllib.error.HTTPError as e:
                err_body = e.read().decode('utf-8')
                try:
                    err_json = json.loads(err_body)
                    err_msg = err_json.get('error', {}).get('message', err_body)
                except Exception:
                    err_msg = err_body
                self._send_json(200, {"ok": False, "error": err_msg})
        except Exception as e:
            self._send_json(200, {"ok": False, "error": str(e)})

    def handle_save_key(self):
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            raw_body = self.rfile.read(content_length).decode('utf-8')
            payload = json.loads(raw_body) if raw_body else {}
            api_key = sanitize_api_key(payload.get('apiKey'))
            if api_key:
                with open(KEY_FILE, 'w') as f:
                    f.write(api_key)
                self._send_json(200, {"ok": True, "message": "API key saved successfully to server!"})
            else:
                if os.path.isfile(KEY_FILE):
                    os.remove(KEY_FILE)
                self._send_json(200, {"ok": True, "message": "API key cleared from server"})
        except Exception as e:
            self._send_json(500, {"ok": False, "error": str(e)})

    def handle_gemini_audit(self):
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            raw_body = self.rfile.read(content_length).decode('utf-8')
            payload = json.loads(raw_body) if raw_body else {}

            query = payload.get('query', '').strip()
            cycle_day = payload.get('cycleDay', 19)
            phase = payload.get('phase', 'luteal')
            phase_label = payload.get('phaseLabel', 'Late Luteal (Slow Motility)')
            api_key = sanitize_api_key(payload.get('apiKey')) or get_stored_gemini_key()

            if not api_key:
                # Cleanly signal fallback to client autonomous clinical engine
                self._send_json(200, {
                    "success": False,
                    "fallback": True,
                    "message": "No Gemini API key configured. Utilizing Autonomous Clinical Motility Engine."
                })
                return

            system_instruction = (
                "You are the world's foremost neuro-gastroenterologist and specialist motility consultant for Emma Butler.\n"
                "EMMA'S CLINICAL & PSYCHO-SOMATIC PROFILE:\n"
                "- Neurogenic slow colonic transit / colonic inertia\n"
                "- Visceral Hypersensitivity & Enteric Nervous System Trauma Loops: Emma undergoes weekly holistic and EMDR therapy with Amanda to reprocess traumatic gut-brain loops and downregulate autonomic alarm reactions.\n"
                "- Adult ADHD Interplay: In the luteal phase, progesterone-mediated dopamine dips heighten sensory magnification, waistband hyperfixation, and anxiety over tummy appearance. Always reassure her that symptoms are neuro-chemical and physiological.\n"
                "- Abdomino-Phrenic Dyssynergia (APD): paradoxical diaphragmatic descent & anterior abdominal wall protrusion triggered by gas, fermentation, or gastric cold shock\n"
                "- Splenic flexure gas trapping causing sharp left subcostal rib pain/pressure\n"
                "- Risk of paradoxical liquid bypass / diarrhea if fluid backs up behind retained stool\n"
                "- Medications & Routine: Linaclotide 290mcg (morning secretagogue), Mestinon 180mg daily (cholinergic parasympathetic boost), Prucalopride 2mg (bedtime 5-HT4 propulsive wave trigger), Senna tea (occasional rescue anthraquinone stimulant for severe delay), Electrolytes in water (sodium/potassium/magnesium for colonic mucosal hydration and secretagogue fluid draw), and EAAs (Essential Amino Acids) for muscular energy and repair without GI digestive burden.\n"
                "- APD, Gassiness & Burpiness: Emma tracks upper vs lower bloating, gassiness, and burpiness (supragastric belching, aerophagia, or stuck gas) to distinguish true transit from diaphragmatic spasm.\n"
                "- STRICT Dietary Rules: 100% garlic-free & onion-free (all alliums banned), 100% gluten-free, lactose-free only, low-FODMAP, minimal harsh insoluble fiber.\n"
                "- STRICT NO MACROS / CALORIES RULE: Emma does NOT track calories or macros (P/C/F) due to ADHD sensory/anxiety triggers. NEVER mention calories, macros, grams of protein/carbs/fat, or calorie targets in your responses. Focus purely on digestive kinetics, transit comfort, and gut mechanics.\n"
                "- BANANA & CARBOHYDRATE SCIENCE (EMMA'S FUEL): Firm Cavendish bananas (yellow with slight green tips) or frozen bananas in shakes (100g–115g+) are Monash low-FODMAP certified. They are rich in gut-protective resistant starch (RS2) that feeds colonic butyrate bacteria rather than fermenting into gas. DO NOT restrict Emma to 40–50g banana; when paired with Kallo puffed white rice cakes, M&S Made Without Wheat gluten-free flakes, and sunflower/almond butter, this provides essential, bloat-free clean carbohydrate fuel for adult ADHD focus and active days without triggering APD or splenic flexure pain.\n"
                "- EMMA'S 21 VERIFIED PERSONAL SAFE RECIPES (Always approve with theme 'green' & badge 'Safe to Enjoy'):\n"
                "  * Dinners: Fish & Prawn Rice Bowl, Tuna & Prawn Stirfried Rice Bowl (130g Rice), Prawn Rice Poke Bowl (200g Rice), MORE Prawn Rice Poke Bowl (170g Rice), Turkey Bolognese & Rice Bowl (120g Rice), Turkey Bolognese & Butternut Squash Bowl, Turkey Bolognese & Quinoa Bowl, Tuna & Egg White Jacket Potato.\n"
                "  * Breakfasts: Banana Almond Rice Cakes (x3), Crispy Berry & Banana Yogurt Breakfast Bowl (115g Banana), Homemade Perfect Matcha Shake, Cacao Homemade Perfect Matcha Shake, Form Homemade Perfect Matcha Shake.\n"
                "  * Lunches: Turkey Burger & Marmite Rice Cakes (6 EW), Spinach Eggs (w) & RC, Ham & Egg Rice Cakes, Tuna & Beetroot Rice Cakes.\n"
                "  * Bulk Prep: Cottage Cheese Turkey Burgers (Makes 7), Turkey & Veggie Bolognese Base (Makes 3).\n"
                "  * Desserts: M&S Strawb Frito (120g), Oddono's Banana or Fruit Sorbet (in a cup).\n"
                "- BEVERAGE & FERMENTATION MANDATES:\n"
                "  * BEER / LAGER / CRAFT BEER / ALES / STOUTS: NEVER mark as 'Safe to Enjoy' or theme 'green'! Contains barley gluten, brewer's yeast (Saccharomyces), and dissolved CO2 carbonation. CO2 stretches the gastric fundus, firing the visco-phrenic reflex and triggering immediate downward diaphragmatic spasm (APD) and severe left-rib splenic flexure gas trapping. MUST be marked theme 'red' with badge 'High Trigger — Safe Swap' (swap to 100% Blue Agave Blanco Tequila Soda + Lime or crisp dry white wine).\n"
                "  * CIDER & PERRY: NEVER mark as safe! Fermented apples/pears contain high-FODMAP sorbitol (sugar alcohol polyol) and excess free fructose. Causes massive osmotic fluid shifts and clashes dangerously with Linaclotide 290mcg, provoking painful watery bypass and gas. MUST be marked theme 'red' with badge 'High Trigger — Safe Swap'.\n"
                "  * CARBONATED DRINKS & SODAS: Dilates the gastric fundus and mechanically forces the diaphragm down (theme 'red').\n"
                "  * ALLIUMS & GLUTEN: Any dish containing garlic, onions, shallots, wheat, or barley MUST be marked theme 'red' with safe gut-friendly swap recommendations.\n"
                "  * UNVERIFIED / AMBIGUOUS DISHES: If a dish is not explicitly confirmed safe, NEVER say 'Specialist Approved' or 'Safe to Enjoy' without warning about hidden allium powders (stocks/seasoning), dairy cream, or wheat thickeners (use theme 'amber' with badge 'Screening & Verification Needed').\n"
                f"- ENDOCRINE & MIRENA COIL STATUS: Emma had a brand-new 52mg Mirena IUS fitted on 5th October 2026 (replacing her previous April 2021 coil). Despite Mirena amenorrhea (no menstrual bleeding), her Oura Ring nocturnal temperature verifies a punctual 28-day ovulatory rhythm (latest Cycle Day 1 reset verified on 14th October 2026 via a -0.68°C progesterone withdrawal plunge; fresh levonorgestrel is already cushioning her luteal bloat severity).\n"
                f"- CURRENT HORMONAL CONTEXT: Cycle Day {cycle_day} ({phase_label}). Explain explicitly how her current hormone levels (progesterone vs estrogen) modulate digestion of this food.\n"
                "TONE: Deeply empathetic, calming, empowering, NEVER restrictive or scolding. Keep language clear, short, and bite-sized in plain English without medical jargon or restaurant ordering scripts so Emma is never overwhelmed.\n\n"
                "You must return ONLY a JSON object matching this schema:\n"
                "{\n"
                '  "theme": "green" | "amber" | "red",\n'
                '  "title": "Short descriptive title with emoji and cycle day",\n'
                '  "badge": "Safe to Enjoy" | "Enjoy with Hacks" | "High Trigger — Safe Swap",\n'
                '  "summary": "1-2 sentence clinical summary of why this is safe or what mechanism requires adjustment",\n'
                '  "metrics": {\n'
                '    "gastricTransitMinutes": number (estimated minutes in stomach, e.g. 50-120),\n'
                '    "gastricTransitLabel": "e.g. 75 mins (Normal/Slow)",\n'
                '    "bristolForecast": "e.g. Type 4 (Ideal Smooth) or Type 6 (Watery Surge Risk)",\n'
                '    "apdRiskPercent": number (0 to 100),\n'
                '    "apdRiskLabel": "Low (12%)" | "Moderate (42%)" | "High (76%)",\n'
                '    "splenicGasPressure": number (0 to 100),\n'
                '    "splenicGasLabel": "Minimal (10%)" | "Moderate (38%)" | "Elevated (78%)"\n'
                '  },\n'
                '  "freedomHacks": ["Actionable tip 1", "Actionable tip 2"],\n'
                '  "tags": ["Tag 1", "Tag 2", "Tag 3"]\n'
                "}"
            )

            prompt = f"Perform an intelligent clinical neuro-gastroenterology assessment on: '{query}'"
            gemini_payload = {
                "contents": [
                    {
                        "parts": [
                            {"text": f"{system_instruction}\n\nMeal Query: {prompt}\nReturn JSON only."}
                        ]
                    }
                ],
                "generationConfig": {
                    "temperature": 0.2,
                    "thinkingConfig": {
                        "thinkingBudget": 4096
                    },
                    "responseMimeType": "application/json"
                }
            }

            used_model, data = call_gemini_api(api_key, gemini_payload, PRIMARY_MODEL, timeout=25)
            parts = data['candidates'][0]['content']['parts']
            text_parts = [p.get('text', '') for p in parts if not p.get('thought')]
            if not text_parts:
                text_parts = [p.get('text', '') for p in parts]
            raw_text = text_parts[-1].strip()
            if raw_text.startswith("```"):
                lines = raw_text.splitlines()
                if lines[0].startswith("```"):
                    lines = lines[1:]
                if lines and lines[-1].startswith("```"):
                    lines = lines[:-1]
                raw_text = "\n".join(lines).strip()
            parsed_json = json.loads(raw_text)
            self._send_json(200, {
                "success": True,
                "source": "gemini-3.8-flash",
                "modelUsed": used_model,
                "data": parsed_json
            })
        except urllib.error.HTTPError as e:
            try:
                err_body = e.read().decode('utf-8')
            except Exception:
                err_body = str(e)
            self._send_json(200, {
                "success": False,
                "fallback": True,
                "error": f"Gemini API error ({e.code}): {err_body}"
            })
        except Exception as e:
            self._send_json(200, {
                "success": False,
                "fallback": True,
                "error": str(e)
            })

    def handle_polish_note(self):
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            raw_body = self.rfile.read(content_length).decode('utf-8')
            payload = json.loads(raw_body) if raw_body else {}
            raw_text = payload.get('text', '').strip()
            api_key = payload.get('apiKey') or get_stored_gemini_key()

            if not raw_text:
                self._send_json(200, {"success": True, "text": ""})
                return

            if not api_key:
                self._send_json(200, {"success": False, "fallback": True})
                return

            prompt = (
                "You are an expert clinical medical transcriptionist for Emma Butler.\n"
                "Clean up and accurately format Emma's spoken daily check-in note, correcting speech-to-text recognition errors, removing verbal fillers (um, ah, like), fixing run-on sentences, and setting proper medical capitalization.\n"
                "CRITICAL: Keep her meaning, tone, and specific symptoms 100% authentic and intact. Do not add advice or commentary.\n"
                "EMMA'S CLINICAL GLOSSARY (Speech-to-text fixes):\n"
                "- Oddono's (banana sorbet in a cup, Italian gelato - NEVER 'a donos' or 'donuts')\n"
                "- Linaclotide (290mcg morning peptide secretagogue, 40-min fast window - NOT 'line a clot hide')\n"
                "- Mestinon (180mg cholinergic prokinetic - NOT 'mess tin on')\n"
                "- Prucalopride (5-HT4 agonist)\n"
                "- Movicol (osmotic laxative)\n"
                "- UDCA (ursodeoxycholic acid)\n"
                "- APD (Abdomino-Phrenic Dyssynergia - diaphragmatic descent reflex)\n"
                "- Splenic flexure (left rib subcostal bend)\n"
                "- Bristol 4 (formed smooth stool) / Bristol 1 (hard pellets) / Bristol 6/7 (watery)\n"
                "- Watery bypass (liquid stool passing around solid plug)\n"
                "- Third Space (cold plunge / sauna)\n"
                "- Form Nutrition (blueberry protein shake)\n"
                "- Sticks'n'Sushi / Dishoom / Propercorn\n"
                f"Emma's spoken note: \"{raw_text}\"\n\n"
                "Return ONLY the cleaned, accurately transcribed text with zero surrounding markdown, quotes, or explanation."
            )

            req_body = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.2,
                    "thinkingConfig": {
                        "thinkingBudget": 1024
                    },
                    "maxOutputTokens": 600
                }
            }

            used_model, resp_data = call_gemini_api(api_key, req_body, PRIMARY_MODEL, timeout=15)
            parts = resp_data.get('candidates', [{}])[0].get('content', {}).get('parts', [])
            text_parts = [p.get('text', '') for p in parts if not p.get('thought')]
            if not text_parts:
                text_parts = [p.get('text', '') for p in parts]
            polished = text_parts[-1].strip()
            # Strip any surrounding quotes if returned
            if polished.startswith('"') and polished.endswith('"'):
                polished = polished[1:-1].strip()
            self._send_json(200, {"success": True, "text": polished, "model": used_model})
        except Exception as e:
            self._send_json(200, {"success": False, "fallback": True, "error": str(e)})

    def handle_gemini_exercise_audit(self):
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            raw_body = self.rfile.read(content_length).decode('utf-8')
            payload = json.loads(raw_body) if raw_body else {}

            query = payload.get('query', '').strip()
            cycle_day = payload.get('cycleDay', 19)
            phase = payload.get('phase', 'luteal')
            phase_label = payload.get('phaseLabel', 'Late Luteal (Slow Motility)')
            luteal_double = payload.get('lutealDoubleDuration', True)
            api_key = sanitize_api_key(payload.get('apiKey')) or get_stored_gemini_key()

            if not api_key:
                fallback_data = generate_autonomous_exercise_audit(query, cycle_day, phase, luteal_double)
                self._send_json(200, {
                    "success": True,
                    "fallback": True,
                    "source": "autonomous-clinical-engine",
                    "data": fallback_data
                })
                return

            double_note_instruction = (
                f"- LUTEAL DURATION HACK ACTIVE: In luteal (progesterone high), Emma performs gentle, low-intensity steady-state (LISS) movement for TWICE AS LONG (e.g. 60–80 mins of gentle incline walking, restorative reformer, or low-cadence mobility) instead of short vigorous bursts. Doubling gentle duration stimulates colonic lymphatic flow and rhythmic peristalsis without triggering sympathetic adrenal gut-shutdown.\n"
                if luteal_double else
                "- Standard duration (30–45 mins).\n"
            )

            system_instruction = (
                "You are the world's foremost neuro-gastroenterologist and specialist sports endocrinologist for Emma Butler.\n"
                "EMMA'S CLINICAL & EXERCISE PHYSIOLOGY PROFILE:\n"
                "- Neurogenic slow colonic transit / colonic inertia + Abdomino-Phrenic Dyssynergia (APD).\n"
                "- SPLANCHNIC BLOOD FLOW PHYSIOLOGY: Vigorous cardio (e.g. max-effort sprints, anaerobic interval runs, fast tempo running) triggers sympathetic vasoconstriction, diverting arterial blood away from the mesenteric gut vessels to working skeletal muscles. This temporarily paralyzes colonic motility, worsening colonic delay and triggering acute splenic flexure gas and APD diaphragmatic spasm.\n"
                f"- CURRENT HORMONAL CONTEXT: Cycle Day {cycle_day} ({phase_label}). Remember each cycle stage is physiologically distinct: menstrual follicular (Days 1–4) is the silent menses reset with rock-bottom hormones, progesterone withdrawal, and uterine prostaglandins requiring gentle restorative movement; rising follicular (Days 5–13) is the estrogen ramp with climbing estradiol, peak dopamine, faster baseline transit, and high strength tolerance; ovulation (Days 14–16) has peak energy; luteal (Days 17–28) has high progesterone which relaxes bowel smooth muscle, slowing transit and making the diaphragm hyper-reactive.\n"
                f"{double_note_instruction}"
                "- FORMAT MANDATE: Provide all recommendations strictly in NOTE FORMAT (bite-sized bullet notes). Emma has adult ADHD; avoid long paragraphs or overwhelming information about classes.\n\n"
                "You must return ONLY a JSON object matching this schema:\n"
                "{\n"
                '  "theme": "green" | "amber" | "red",\n'
                '  "className": "Standardized class or workout title",\n'
                '  "badge": "Cycle-Safe & Motility-Boosting" | "Safe with Cycle Modifications" | "Caution: High APD / Sympathetic Risk",\n'
                '  "durationNote": "e.g. 60–75 mins (2x Extended Gentle Mode for Cycle Day ' + str(cycle_day) + ')" or "30–45 mins",\n'
                '  "notes": [\n'
                '    "• Short bullet note 1: specific physiological reason for Cycle Day ' + str(cycle_day) + '",\n'
                '    "• Short bullet note 2: gut blood flow, vagal tone, or APD impact",\n'
                '    "• Short bullet note 3: actionable modification or safe swap for this class"\n'
                '  ],\n'
                '  "summary": "1 short crisp sentence in note format",\n'
                '  "tags": ["Tag 1", "Tag 2", "Tag 3"]\n'
                "}"
            )

            prompt = f"Analyze suitability of this exercise/class for Emma on Cycle Day {cycle_day} ({phase_label}): '{query}'"
            gemini_payload = {
                "contents": [
                    {
                        "parts": [
                            {"text": f"{system_instruction}\n\nExercise Query: {prompt}\nReturn JSON only."}
                        ]
                    }
                ],
                "generationConfig": {
                    "temperature": 0.2,
                    "thinkingConfig": {
                        "thinkingBudget": 2048
                    },
                    "responseMimeType": "application/json"
                }
            }

            used_model, data = call_gemini_api(api_key, gemini_payload, PRIMARY_MODEL, timeout=25)
            parts = data['candidates'][0]['content']['parts']
            text_parts = [p.get('text', '') for p in parts if not p.get('thought')]
            if not text_parts:
                text_parts = [p.get('text', '') for p in parts]
            raw_text = text_parts[-1].strip()
            if raw_text.startswith("```"):
                lines = raw_text.splitlines()
                if lines[0].startswith("```"):
                    lines = lines[1:]
                if lines and lines[-1].startswith("```"):
                    lines = lines[:-1]
                raw_text = "\n".join(lines).strip()
            parsed_json = json.loads(raw_text)
            self._send_json(200, {
                "success": True,
                "source": "gemini-3.8-flash",
                "modelUsed": used_model,
                "data": parsed_json
            })
        except urllib.error.HTTPError as e:
            try:
                err_body = e.read().decode('utf-8')
            except Exception:
                err_body = str(e)
            fallback_data = generate_autonomous_exercise_audit(query, cycle_day, phase, luteal_double)
            self._send_json(200, {
                "success": True,
                "fallback": True,
                "source": "autonomous-clinical-engine",
                "data": fallback_data,
                "error": f"Gemini API error ({e.code}): {err_body}"
            })
        except Exception as e:
            fallback_data = generate_autonomous_exercise_audit(query, cycle_day, phase, luteal_double)
            self._send_json(200, {
                "success": True,
                "fallback": True,
                "source": "autonomous-clinical-engine",
                "data": fallback_data,
                "error": str(e)
            })

    def _send_json(self, status, payload):
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode('utf-8'))

if __name__ == '__main__':
    os.chdir(DIRECTORY)
    init_db()
    ThreadingHTTPServer.allow_reuse_address = True

    httpd = None
    try:
        httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    except OSError:
        FALLBACK_PORT = 8080
        httpd = ThreadingHTTPServer(("0.0.0.0", FALLBACK_PORT), Handler)

    def graceful_shutdown(signum, frame):
        print("\n🌸 Shutting down gracefully...")
        if httpd:
            httpd.server_close()
        sys.exit(0)

    try:
        signal.signal(signal.SIGINT, graceful_shutdown)
        signal.signal(signal.SIGTERM, graceful_shutdown)
    except Exception:
        pass

    print(f"============================================================")
    print(f"🌸 Emma Butler's Health & Gut Rhythm Tracker is Live (Production Threading)!")
    print(f"👉 Listening on: 0.0.0.0:{PORT}")
    print(f"👉 Static Directory: {DIRECTORY}")
    print(f"👉 Data Directory: {DATA_DIR}")
    print(f"👉 AI Proxy: /api/gemini-audit enabled")
    print(f"👉 Health Check: /health")
    print(f"============================================================")
    httpd.serve_forever()
