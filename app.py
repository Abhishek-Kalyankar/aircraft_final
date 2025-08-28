#!/usr/bin/env python3
"""

Endpoints:
  - GET  /opensky                      -> live OpenSky data (with small cache)
  - GET  /db?limit=200                 -> latest saved rows from SQLite (history view)
  - POST /db[?lamin&lomin&lamax&lomax] -> fetch from OpenSky now and persist to DB
  - GET  /db/latest[?lamin&lomin&lamax&lomax&since=ISO8601&limit=2000]
                                       -> ONE latest row per icao24 (snapshot for live map)

Env (optional, lifts rate limits):
  OPEN_SKY_USER, OPEN_SKY_PASS

Run:
  pip install "Django>=5.0,<6.0" requests
  python singlepage_django.py runserver 0.0.0.0:8000
"""

import os, sys, time, json, traceback
from datetime import datetime, timezone

# -----------------------------
# Django bootstrap (single file)
# -----------------------------
from django.conf import settings

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-secret-key")
DEBUG = True

if not settings.configured:
    settings.configure(
        DEBUG=DEBUG,
        SECRET_KEY=SECRET_KEY,
        ROOT_URLCONF=__name__,
        ALLOWED_HOSTS=["*"],
        INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth"],
        MIDDLEWARE=[],  # fully minimal
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": os.path.join(BASE_DIR, "aircraft.sqlite3"),
            }
        },
        TIME_ZONE="UTC",
        USE_TZ=True,
        LOGGING={"version": 1, "disable_existing_loggers": False},
    )

import django
django.setup()

from django.db import models, connection
from django.http import JsonResponse, HttpRequest, HttpResponseNotAllowed
from django.urls import path
from django.views.decorators.csrf import csrf_exempt

# -----------------------------
# Model (created without migrations)
# -----------------------------
class Aircraft(models.Model):
    # Core identifiers
    icao24 = models.CharField(max_length=32, db_index=True)
    callsign = models.CharField(max_length=32, null=True, blank=True)
    origin_country = models.CharField(max_length=64, null=True, blank=True)

    # Times from OpenSky (epoch seconds)
    time_position = models.BigIntegerField(null=True, blank=True)
    last_contact = models.BigIntegerField(null=True, blank=True)

    # Position/flight data
    longitude = models.FloatField(null=True, blank=True)
    latitude = models.FloatField(null=True, blank=True)
    baro_altitude = models.FloatField(null=True, blank=True)
    on_ground = models.BooleanField(default=False)
    velocity = models.FloatField(null=True, blank=True)       # m/s
    true_track = models.FloatField(null=True, blank=True)     # degrees
    vertical_rate = models.FloatField(null=True, blank=True)  # m/s
    geo_altitude = models.FloatField(null=True, blank=True)
    squawk = models.CharField(max_length=16, null=True, blank=True)
    spi = models.BooleanField(default=False)
    position_source = models.IntegerField(null=True, blank=True)

    # Computed helpers
    heading_4 = models.CharField(max_length=8, null=True, blank=True)
    heading_8 = models.CharField(max_length=16, null=True, blank=True)
    heading_16 = models.CharField(max_length=8, null=True, blank=True)
    heading_text = models.CharField(max_length=64, null=True, blank=True)
    is_heading_north = models.BooleanField(default=False)

    # Metadata
    recorded_at = models.DateTimeField()  # when we mapped it
    opensky_time = models.BigIntegerField(null=True, blank=True)  # raw "time" from response

    class Meta:
        app_label = "singlefile"
        db_table = "aircraft"

def ensure_schema():
    """Create table if it doesn't exist (no migrations needed)."""
    with connection.cursor() as c:
        c.execute("""
            SELECT name FROM sqlite_master
            WHERE type='table' AND name=%s
        """, [Aircraft._meta.db_table])
        exists = c.fetchone()
    if not exists:
        with connection.schema_editor() as se:
            se.create_model(Aircraft)

ensure_schema()

# Helpful indexes for snapshot queries
def ensure_indexes():
    with connection.cursor() as c:
        # composite index for fast latest-per-icao24 lookups
        c.execute("CREATE INDEX IF NOT EXISTS idx_aircraft_icao24_recorded ON aircraft(icao24, recorded_at DESC)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_aircraft_recorded ON aircraft(recorded_at DESC)")
ensure_indexes()

# -----------------------------
# OpenSky helpers (ported logic)
# -----------------------------
import requests

OPENSKY_URL = "https://opensky-network.org/api/states/all"
OPEN_SKY_USER = os.getenv("OPEN_SKY_USER")
OPEN_SKY_PASS = os.getenv("OPEN_SKY_PASS")

CACHE_TTL = 10
_cache = {"payload": None, "ts": 0.0}

def _norm_bearing(b):
    if b is None:
        return None
    # normalize to [0,360)
    return ((b % 360) + 360) % 360

def heading4(bearing):
    b = _norm_bearing(bearing)
    if b is None: return None
    if b >= 315 or b < 45:  return "North"
    if b < 135:             return "East"
    if b < 225:             return "South"
    return "West"

def heading8(bearing):
    b = _norm_bearing(bearing)
    if b is None: return None
    dirs = ["North","North-East","East","South-East","South","South-West","West","North-West"]
    return dirs[int((b/45)+0.5) % 8]

def heading16(bearing):
    b = _norm_bearing(bearing)
    if b is None: return None
    dirs16 = ["N","NNE","NE","ENE","E","ESE","SE","SSE","S","SSW","SW","WSW","W","WNW","NW","NNW"]
    return dirs16[round(b/22.5) % 16]

def heading_text(bearing):
    b = _norm_bearing(bearing)
    if b is None: return "—"
    return f"{round(b)}° • toward {heading4(b)} ({heading16(b)})"

def map_state(s, opensky_time=None):
    if not s:
        return None
    trk = s[10]
    h4 = heading4(trk)
    return {
        "icao24": s[0],
        "callsign": s[1],
        "origin_country": s[2],
        "time_position": s[3],
        "last_contact": s[4],
        "longitude": s[5],
        "latitude": s[6],
        "baro_altitude": s[7],
        "on_ground": s[8] or False,
        "velocity": s[9],
        "true_track": trk,
        "vertical_rate": s[11],
        "geo_altitude": s[13],
        "squawk": s[14],
        "spi": bool(s[15]) if s[15] is not None else False,
        "position_source": s[16],
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "heading_4": h4,
        "heading_8": heading8(trk),
        "heading_16": heading16(trk),
        "heading_text": heading_text(trk),
        "is_heading_north": (h4 == "North"),
        "opensky_time": opensky_time,
    }

def fetch_opensky(params):
    auth = (OPEN_SKY_USER, OPEN_SKY_PASS) if OPEN_SKY_USER and OPEN_SKY_PASS else None
    r = requests.get(OPENSKY_URL, params=params, auth=auth, timeout=10)
    print(f"OpenSky {r.url} -> {r.status_code}")
    r.raise_for_status()
    return r.json()

# -----------------------------
# Views
# -----------------------------
def _parse_bbox(request: HttpRequest):
    params = {}
    for k in ("lamin", "lomin", "lamax", "lomax"):
        v = request.GET.get(k) or request.POST.get(k)
        if v is not None:
            params[k] = v
    return params

def opensky_view(request: HttpRequest):
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])

    params = _parse_bbox(request)
    now = time.time()

    # serve cached if no bbox and cache valid
    if not params and _cache["payload"] and (now - _cache["ts"] < CACHE_TTL):
        return JsonResponse({"source": "cache", **_cache["payload"]})

    try:
        raw = fetch_opensky(params)
        items = [map_state(s, raw.get("time")) for s in (raw.get("states") or [])]
        items = [x for x in items if x is not None]
        payload = {"aircrafts": items, "time": raw.get("time")}
        _cache.update({"payload": payload, "ts": now})
        return JsonResponse({"source": "OpenSky", **payload})
    except Exception as e:
        print("OpenSky failed:", e)
        if _cache["payload"]:
            return JsonResponse({"source": "cache-last", **_cache["payload"]})
        return JsonResponse({"error": f"Upstream error: {e.__class__.__name__}: {e}"},
                            status=502)

@csrf_exempt
def db_view(request: HttpRequest):
    """
    GET  -> list latest saved rows (limit=?), JSON   (history browser)
    POST -> fetch from OpenSky (optional bbox) and persist; returns counts
    """
    if request.method == "GET":
        try:
            limit = int(request.GET.get("limit", "200"))
        except ValueError:
            limit = 200
        qs = (Aircraft.objects
              .order_by("-recorded_at")
              .values())
        data = list(qs[:max(1, min(limit, 5000))])
        return JsonResponse({"count": len(data), "items": data})

    elif request.method == "POST":
        params = _parse_bbox(request)
        try:
            raw = fetch_opensky(params)
            t = raw.get("time")
            states = raw.get("states") or []
            saved = 0
            nowdt = datetime.now(timezone.utc)

            # bulk create in chunks for speed
            objs = []
            for s in states:
                m = map_state(s, t)
                if not m:
                    continue
                objs.append(Aircraft(
                    icao24=m["icao24"] or "",
                    callsign=(m["callsign"] or "").strip() or None,
                    origin_country=m["origin_country"],
                    time_position=m["time_position"],
                    last_contact=m["last_contact"],
                    longitude=m["longitude"],
                    latitude=m["latitude"],
                    baro_altitude=m["baro_altitude"],
                    on_ground=m["on_ground"],
                    velocity=m["velocity"],
                    true_track=m["true_track"],
                    vertical_rate=m["vertical_rate"],
                    geo_altitude=m["geo_altitude"],
                    squawk=m["squawk"],
                    spi=m["spi"],
                    position_source=m["position_source"],
                    heading_4=m["heading_4"],
                    heading_8=m["heading_8"],
                    heading_16=m["heading_16"],
                    heading_text=m["heading_text"],
                    is_heading_north=m["is_heading_north"],
                    recorded_at=nowdt,
                    opensky_time=m["opensky_time"],
                ))
                if len(objs) >= 500:
                    Aircraft.objects.bulk_create(objs)
                    saved += len(objs)
                    objs = []
            if objs:
                Aircraft.objects.bulk_create(objs)
                saved += len(objs)

            return JsonResponse({
                "source": "OpenSky",
                "opensky_states": len(states),
                "saved": saved,
                "opensky_time": t,
            })
        except Exception as e:
            traceback.print_exc()
            return JsonResponse({"error": f"DB save failed: {e.__class__.__name__}: {e}"},
                                status=500)
    else:
        return HttpResponseNotAllowed(["GET", "POST"])

# -------- Snapshot endpoint for live 10s polling --------
from django.utils.dateparse import parse_datetime

def _parse_float(qs, key):
    v = qs.get(key)
    if v is None: return None
    try: return float(v)
    except: return None

def _bbox_where(params):
    clauses = []
    args = []
    lamin = _parse_float(params, "lamin")
    lomin = _parse_float(params, "lomin")
    lamax = _parse_float(params, "lamax")
    lomax = _parse_float(params, "lomax")
    if lamin is not None: clauses.append("a.latitude >= ?");  args.append(lamin)
    if lamax is not None: clauses.append("a.latitude <= ?");  args.append(lamax)
    if lomin is not None: clauses.append("a.longitude >= ?"); args.append(lomin)
    if lomax is not None: clauses.append("a.longitude <= ?"); args.append(lomax)
    return clauses, args

def _since_where(params):
    since = params.get("since")
    if not since:
        return None, []
    # accept ISO8601 (e.g. "2025-08-28T05:12:00Z")
    dt = parse_datetime(since) or parse_datetime(since.replace("Z","+00:00"))
    if not dt:
        return None, []
    return "a.recorded_at >= ?", [dt.isoformat()]

def _limit_param(params, default=2000, maxcap=5000):
    try:
        return max(1, min(int(params.get("limit", str(default))), maxcap))
    except:
        return default

def _latest_rows(params):
    """
    Returns latest row per icao24, optionally bbox+since filtered.
    Uses raw SQL for SQLite efficiency.
    """
    clauses, args = _bbox_where(params)
    since_clause, since_args = _since_where(params)
    if since_clause:
        clauses.append(since_clause)
        args += since_args

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    limit = _limit_param(params)

    sql = f"""
        SELECT a.*
        FROM aircraft a
        JOIN (
            SELECT icao24, MAX(recorded_at) AS max_rec
            FROM aircraft
            GROUP BY icao24
        ) t
          ON a.icao24 = t.icao24 AND a.recorded_at = t.max_rec
        {where_sql}
        ORDER BY a.recorded_at DESC
        LIMIT ?
    """
    args2 = args + [limit]
    with connection.cursor() as c:
        c.execute(sql, args2)
        cols = [col[0] for col in c.description]
        rows = [dict(zip(cols, r)) for r in c.fetchall()]
    return rows

def iso_utc_now():
    return datetime.now(timezone.utc).isoformat()

def latest_view(request: HttpRequest):
    """
    GET /db/latest[?lamin&lomin&lamax&lomax&since=ISO8601&limit=2000]
    Returns ONE latest row per icao24 (snapshot), optionally filtered.
    Designed for polling every ~10s by the frontend map.
    """
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])

    items = _latest_rows(request.GET)
    snapshot = {
        "snapshot_generated_at": iso_utc_now(),
        "count": len(items),
        "items": items,
    }
    return JsonResponse(snapshot)

# -----------------------------
# URLConf
# -----------------------------
urlpatterns = [
    path("db", opensky_view),
    path("db/", opensky_view),
    path("opensky", db_view),
    path("opensky/", db_view),
    path("db/latest", latest_view),
    path("db/latest/", latest_view),
]


# -----------------------------
# CLI
# -----------------------------
from django.core.management import execute_from_command_line

if __name__ == "__main__":
    # Example (Windows PowerShell):
    #   $env:OPEN_SKY_USER="your_username"; $env:OPEN_SKY_PASS="your_password"
    # Example (macOS/Linux):
    #   export OPEN_SKY_USER=your_username
    #   export OPEN_SKY_PASS=your_password
    execute_from_command_line(sys.argv)
