"""
Strava connection for the Garmin dashboard (OAuth 2.0, stateless).

Flow:
  1. The browser opens GET /api/strava/authorize?return_to=<dashboard URL>&state=<random>.
     We redirect to Strava's consent page. The user signs in on strava.com; we never see a password.
  2. Strava sends the user back to GET /api/strava/callback. We exchange the one-time code for tokens using
     the client secret (a Render environment variable) and send the refresh token back to the dashboard in
     the URL fragment, together with the browser's state value so it can reject forged callbacks.
  3. The browser keeps the refresh token and posts it to /api/strava/sync or /api/strava/activity/<id>/laps.
     Each call refreshes a short-lived access token and returns the newest refresh token (Strava rotates it).
     Nothing is stored on this server.

Environment:
  STRAVA_CLIENT_ID, STRAVA_CLIENT_SECRET  from https://www.strava.com/settings/api
  STRAVA_REDIRECT_URI (optional)          defaults to https://<this host>/api/strava/callback
"""

import base64
import json
import os
import re
from urllib.parse import urlencode, urlparse

import requests
from flask import Blueprint, jsonify, redirect, request

STRAVA_AUTHORIZE = "https://www.strava.com/oauth/authorize"
STRAVA_TOKEN = "https://www.strava.com/oauth/token"
STRAVA_REVOKE = "https://www.strava.com/oauth/revoke"
STRAVA_API = "https://www.strava.com/api/v3"
SCOPE = "read,activity:read_all"
TIMEOUT = 20
MAX_PAGES = 5  # 5 × 200 activities per sync, well inside Strava's read limits

STATE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
GEAR_RE = re.compile(r"^[bg]\d{1,15}$")  # Strava gear ids: g… shoes, b… bikes
MAX_GEAR = 20

# Strava workout_type: runs 0 default, 1 race, 2 long run, 3 workout; rides 10 default, 11 race, 12 workout.
WORKOUT_TYPES = {1: "race", 2: "long", 3: "workout", 11: "race", 12: "workout"}

SPORTS = {
    "running": {"Run", "TrailRun", "VirtualRun"},
    "cycling": {"Ride", "VirtualRide", "GravelRide", "MountainBikeRide", "EBikeRide", "EMountainBikeRide", "Velomobile", "Handcycle"},
    "swimming": {"Swim"},
    "walking": {"Walk"},
    "hiking": {"Hike"},
    "strength_training": {"WeightTraining", "Crossfit"},
    "yoga": {"Yoga", "Pilates"},
}


def create_blueprint(allowed_origins):
    bp = Blueprint("strava", __name__)
    allowed = {o.rstrip("/") for o in allowed_origins}

    def configured():
        return bool(os.environ.get("STRAVA_CLIENT_ID") and os.environ.get("STRAVA_CLIENT_SECRET"))

    def redirect_uri():
        explicit = os.environ.get("STRAVA_REDIRECT_URI")
        if explicit:
            return explicit
        host = request.headers.get("X-Forwarded-Host") or request.host
        scheme = "http" if host.startswith(("localhost", "127.0.0.1")) else "https"
        return f"{scheme}://{host}/api/strava/callback"

    def safe_return_to(url):
        """Only send people back to the dashboard's own origins (no open redirect)."""
        if not url:
            return None
        p = urlparse(url)
        origin = f"{p.scheme}://{p.netloc}"
        if p.scheme not in ("http", "https") or origin not in allowed:
            return None
        return f"{origin}{p.path or '/'}"

    def pack_state(state, return_to):
        raw = json.dumps({"s": state, "r": return_to}, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    def unpack_state(packed):
        try:
            raw = base64.urlsafe_b64decode(packed + "=" * (-len(packed) % 4))
            d = json.loads(raw)
            return str(d.get("s", "")), str(d.get("r", ""))
        except (ValueError, TypeError):
            return "", ""

    def back_to_dashboard(return_to, **params):
        return redirect(f"{return_to}#/strava?{urlencode(params)}", code=302)

    def refresh(refresh_token):
        r = requests.post(
            STRAVA_TOKEN,
            data={
                "client_id": os.environ["STRAVA_CLIENT_ID"],
                "client_secret": os.environ["STRAVA_CLIENT_SECRET"],
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
            timeout=TIMEOUT,
        )
        if r.status_code in (400, 401):
            raise PermissionError("strava_auth_failed")
        r.raise_for_status()
        return r.json()

    def api_get(path, access_token, params=None):
        r = requests.get(f"{STRAVA_API}{path}", headers={"Authorization": f"Bearer {access_token}"}, params=params, timeout=TIMEOUT)
        if r.status_code == 401:
            raise PermissionError("strava_auth_failed")
        if r.status_code == 429:
            raise OverflowError("strava_rate_limited")
        r.raise_for_status()
        return r.json()

    def body_token():
        body = request.get_json(silent=True) or {}
        token = body.get("refresh_token")
        if not isinstance(token, str) or not 10 <= len(token) <= 200:
            return body, None
        return body, token

    def fail(e):
        if isinstance(e, PermissionError):
            return jsonify({"error": "strava_auth_failed", "message": "Strava access was revoked or expired. Connect Strava again."}), 401
        if isinstance(e, OverflowError):
            return jsonify({"error": "strava_rate_limited", "message": "Strava's request limit was reached. Try again in 15 minutes."}), 429
        return jsonify({"error": "strava_failed", "message": "Strava did not respond. Try again later."}), 502

    @bp.route("/api/strava/status")
    def status():
        return jsonify({"configured": configured()})

    @bp.route("/api/strava/authorize")
    def authorize():
        return_to = safe_return_to(request.args.get("return_to"))
        state = request.args.get("state", "")
        if not return_to or not STATE_RE.match(state):
            return jsonify({"error": "bad_request", "message": "Invalid return address or state."}), 400
        if not configured():
            return back_to_dashboard(return_to, state=state, error="strava_not_configured")
        q = {
            "client_id": os.environ["STRAVA_CLIENT_ID"],
            "redirect_uri": redirect_uri(),
            "response_type": "code",
            "approval_prompt": "auto",
            "scope": SCOPE,
            "state": pack_state(state, return_to),
        }
        return redirect(f"{STRAVA_AUTHORIZE}?{urlencode(q)}", code=302)

    @bp.route("/api/strava/callback")
    def callback():
        state, return_to = unpack_state(request.args.get("state", ""))
        return_to = safe_return_to(return_to)
        if not return_to or not STATE_RE.match(state):
            return jsonify({"error": "bad_request", "message": "Invalid state."}), 400
        if request.args.get("error"):
            return back_to_dashboard(return_to, state=state, error="access_denied")
        code = request.args.get("code", "")
        if not code or not configured():
            return back_to_dashboard(return_to, state=state, error="strava_not_configured" if not configured() else "missing_code")
        try:
            r = requests.post(
                STRAVA_TOKEN,
                data={
                    "client_id": os.environ["STRAVA_CLIENT_ID"],
                    "client_secret": os.environ["STRAVA_CLIENT_SECRET"],
                    "code": code,
                    "grant_type": "authorization_code",
                },
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            tok = r.json()
        except requests.RequestException:
            return back_to_dashboard(return_to, state=state, error="token_exchange_failed")
        athlete = tok.get("athlete") or {}
        name = " ".join(x for x in (athlete.get("firstname"), athlete.get("lastname")) if x) or "Strava athlete"
        return back_to_dashboard(
            return_to,
            state=state,
            refresh_token=tok.get("refresh_token", ""),
            scope=request.args.get("scope", ""),
            athlete=name,
        )

    @bp.route("/api/strava/sync", methods=["POST"])
    def sync():
        body, token = body_token()
        if not token:
            return jsonify({"error": "bad_request", "message": "Missing Strava token."}), 400
        if not configured():
            return jsonify({"error": "strava_not_configured", "message": "Strava is not set up on the server."}), 503
        after = body.get("after")
        try:
            tok = refresh(token)
            access = tok["access_token"]
            raw = []
            for page in range(1, MAX_PAGES + 1):
                params = {"per_page": 200, "page": page}
                if isinstance(after, (int, float)) and after > 0:
                    params["after"] = int(after)
                batch = api_get("/athlete/activities", access, params)
                raw.extend(batch)
                if len(batch) < 200:
                    break
        except (PermissionError, OverflowError, requests.RequestException) as e:
            return fail(e)
        return jsonify({
            "success": True,
            "refresh_token": tok.get("refresh_token", token),
            "data": {"activities": [map_activity(a) for a in raw if isinstance(a, dict)], "complete": len(raw) < 200 * MAX_PAGES},
        })

    @bp.route("/api/strava/gear", methods=["POST"])
    def gear():
        """Name and total distance of the athlete's shoes and bikes, by gear id (one Strava call per id)."""
        body, token = body_token()
        if not token:
            return jsonify({"error": "bad_request", "message": "Missing Strava token."}), 400
        if not configured():
            return jsonify({"error": "strava_not_configured", "message": "Strava is not set up on the server."}), 503
        ids = body.get("ids")
        ids = [i for i in ids if isinstance(i, str) and GEAR_RE.match(i)] if isinstance(ids, list) else []
        ids = list(dict.fromkeys(ids))[:MAX_GEAR]
        try:
            tok = refresh(token)
            access = tok["access_token"]
            out = []
            for gid in ids:
                try:
                    g = api_get(f"/gear/{gid}", access)
                except requests.RequestException:
                    continue  # one missing or deleted item should not hide the rest
                if isinstance(g, dict):
                    out.append(map_gear(gid, g))
        except (PermissionError, OverflowError, requests.RequestException) as e:
            return fail(e)
        return jsonify({"refresh_token": tok.get("refresh_token", token), "gear": out})

    @bp.route("/api/strava/activity/<int:activity_id>/laps", methods=["POST"])
    def laps(activity_id):
        _, token = body_token()
        if not token:
            return jsonify({"error": "bad_request", "message": "Missing Strava token."}), 400
        if not configured():
            return jsonify({"error": "strava_not_configured", "message": "Strava is not set up on the server."}), 503
        try:
            tok = refresh(token)
            raw = api_get(f"/activities/{activity_id}/laps", tok["access_token"])
        except (PermissionError, OverflowError, requests.RequestException) as e:
            return fail(e)
        splits = [
            {
                "index": i + 1,
                "distance": lap.get("distance") or 0,
                "duration": lap.get("moving_time") or lap.get("elapsed_time") or 0,
                "avgHR": lap.get("average_heartrate"),
                "maxHR": lap.get("max_heartrate"),
                "avgSpeed": lap.get("average_speed"),
                "elevationGain": lap.get("total_elevation_gain"),
            }
            for i, lap in enumerate(raw if isinstance(raw, list) else [])
        ]
        return jsonify({"refresh_token": tok.get("refresh_token", token), "splits": splits})

    @bp.route("/api/strava/activity/<int:activity_id>/detail", methods=["POST"])
    def detail(activity_id):
        """Laps, per-km splits, time series and extra metrics for one activity (3 Strava calls)."""
        _, token = body_token()
        if not token:
            return jsonify({"error": "bad_request", "message": "Missing Strava token."}), 400
        if not configured():
            return jsonify({"error": "strava_not_configured", "message": "Strava is not set up on the server."}), 503
        try:
            tok = refresh(token)
            access = tok["access_token"]
            act = api_get(f"/activities/{activity_id}", access)
            raw_laps = api_get(f"/activities/{activity_id}/laps", access)
            streams = api_get(
                f"/activities/{activity_id}/streams",
                access,
                {"keys": "time,distance,heartrate,altitude,cadence,velocity_smooth,latlng", "key_by_type": "true", "resolution": "medium"},
            )
        except (PermissionError, OverflowError, requests.RequestException) as e:
            return fail(e)
        laps_out = [
            {
                "index": i + 1,
                "distance": lap.get("distance") or 0,
                "duration": lap.get("moving_time") or lap.get("elapsed_time") or 0,
                "avgHR": lap.get("average_heartrate"),
                "maxHR": lap.get("max_heartrate"),
                "avgSpeed": lap.get("average_speed"),
                "elevationGain": lap.get("total_elevation_gain"),
            }
            for i, lap in enumerate(raw_laps if isinstance(raw_laps, list) else [])
        ]
        km = [
            {
                "index": s.get("split") or i + 1,
                "distance": s.get("distance") or 0,
                "duration": s.get("moving_time") or s.get("elapsed_time") or 0,
                "elev": s.get("elevation_difference"),
                "avgHR": s.get("average_heartrate"),
            }
            for i, s in enumerate(act.get("splits_metric") or [])
        ]
        return jsonify({
            "refresh_token": tok.get("refresh_token", token),
            "splits": laps_out,
            "kmSplits": km,
            "streams": strava_streams(streams, act.get("sport_type") or act.get("type") or ""),
            "gpsRoute": strava_route(streams),
            "metrics": {
                "calories": act.get("calories"),
                "movingDuration": act.get("moving_time"),
                "elapsedDuration": act.get("elapsed_time"),
                "maxSpeed": act.get("max_speed"),
                "avgSpeed": act.get("average_speed"),
                "avgCadence": foot_cadence(act.get("average_cadence"), act.get("sport_type") or act.get("type") or ""),
                "avgPower": act.get("average_watts"),
                "elevationGain": act.get("total_elevation_gain"),
                "maxElevation": act.get("elev_high"),
                "minElevation": act.get("elev_low"),
                "avgTempC": act.get("average_temp"),
            },
            "device": act.get("device_name"),
        })

    @bp.route("/api/strava/disconnect", methods=["POST"])
    def disconnect():
        _, token = body_token()
        if not token or not configured():
            return jsonify({"success": True, "revoked": False})
        basic = base64.b64encode(f"{os.environ['STRAVA_CLIENT_ID']}:{os.environ['STRAVA_CLIENT_SECRET']}".encode()).decode()
        try:
            r = requests.post(STRAVA_REVOKE, headers={"Authorization": f"Basic {basic}"}, data={"token": token, "token_type_hint": "refresh_token"}, timeout=TIMEOUT)
            revoked = r.status_code == 200
        except requests.RequestException:
            revoked = False
        return jsonify({"success": True, "revoked": revoked})

    return bp


FOOT = {"Run", "TrailRun", "VirtualRun", "Walk", "Hike"}


def foot_cadence(value, sport_type):
    """Strava reports running and walking cadence per leg; double it to steps per minute."""
    if not isinstance(value, (int, float)):
        return None
    return value * 2 if sport_type in FOOT else value


def strava_streams(raw, sport_type):
    """Strava streams keyed by type -> rows of {t, d, hr, v, el, cad}, at most 400 rows."""
    if not isinstance(raw, dict):
        return None
    data = {k: (v.get("data") if isinstance(v, dict) else None) for k, v in raw.items()}
    t = data.get("time") or []
    rows = []
    for i, ti in enumerate(t):
        def at(key):
            arr = data.get(key)
            return arr[i] if isinstance(arr, list) and i < len(arr) and isinstance(arr[i], (int, float)) else None
        rows.append({"t": ti, "d": at("distance"), "hr": at("heartrate"), "v": at("velocity_smooth"), "el": at("altitude"), "cad": foot_cadence(at("cadence"), sport_type)})
    if not rows:
        return None
    if len(rows) > 400:
        step = len(rows) / 400
        rows = [rows[int(i * step)] for i in range(400)] + [rows[-1]]
    return rows


def strava_route(raw, limit=1000):
    """The latlng stream as [{lat, lon, elevation}], at most `limit` points. Empty for indoor activities."""
    if not isinstance(raw, dict):
        return []
    latlng = (raw.get("latlng") or {}).get("data") if isinstance(raw.get("latlng"), dict) else None
    alt = (raw.get("altitude") or {}).get("data") if isinstance(raw.get("altitude"), dict) else None
    if not isinstance(latlng, list):
        return []
    out = []
    for i, p in enumerate(latlng):
        if isinstance(p, (list, tuple)) and len(p) == 2 and all(isinstance(x, (int, float)) for x in p):
            el = alt[i] if isinstance(alt, list) and i < len(alt) and isinstance(alt[i], (int, float)) else None
            out.append({"lat": p[0], "lon": p[1], "elevation": el})
    if len(out) > limit:
        step = len(out) / limit
        out = [out[int(i * step)] for i in range(limit)] + [out[-1]]
    return out


def sport_of(sport_type):
    for name, types in SPORTS.items():
        if sport_type in types:
            return name
    return "other"


def strip_zone(value):
    """Strava's start_date_local is local wall time but carries a misleading 'Z'."""
    if not value:
        return ""
    return str(value).replace("T", " ").rstrip("Z")[:19]


def map_activity(a):
    sport_type = a.get("sport_type") or a.get("type") or ""
    return {
        "activityId": f"strava-{a.get('id')}",
        "activityType": sport_of(sport_type),
        "activityName": a.get("name") or sport_type,
        "startTime": strip_zone(a.get("start_date_local")),
        "startTimeGMT": strip_zone(a.get("start_date")),
        "duration": a.get("moving_time") or a.get("elapsed_time") or 0,
        "distance": a.get("distance"),
        "calories": None,
        "averageHR": a.get("average_heartrate"),
        "maxHR": a.get("max_heartrate"),
        "elevationGain": a.get("total_elevation_gain"),
        "hasGPS": bool((a.get("map") or {}).get("summary_polyline")),
        "source": "strava",
        "sportType": sport_type or None,
        "workoutType": WORKOUT_TYPES.get(a.get("workout_type")),
        "indoor": bool(a.get("trainer")),
        "commute": bool(a.get("commute")),
        "elapsedTime": a.get("elapsed_time"),
        "maxSpeed": a.get("max_speed"),
        "avgCadence": foot_cadence(a.get("average_cadence"), sport_type),
        "avgPower": a.get("average_watts"),
        "weightedPower": a.get("weighted_average_watts"),
        "powerMeasured": bool(a.get("device_watts")),
        "kilojoules": a.get("kilojoules"),
        "relativeEffort": a.get("suffer_score"),
        "prCount": a.get("pr_count"),
        "achievementCount": a.get("achievement_count"),
        "gearId": a.get("gear_id") if isinstance(a.get("gear_id"), str) and GEAR_RE.match(a.get("gear_id")) else None,
    }


def map_gear(gid, g):
    name = g.get("name") or g.get("nickname") or " ".join(x for x in (g.get("brand_name"), g.get("model_name")) if x) or gid
    return {
        "id": gid,
        "kind": "shoe" if gid.startswith("g") else "bike",
        "name": str(name)[:80],
        "distance": g.get("distance") if isinstance(g.get("distance"), (int, float)) else None,
        "retired": bool(g.get("retired")),
        "primary": bool(g.get("primary")),
    }
