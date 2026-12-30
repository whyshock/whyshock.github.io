"""
Garmin Connect Data Sync API — Multi-user.
Any user can POST their Garmin credentials, we fetch their data and return JSON.
Credentials are never stored — used only for the duration of the request.

Deployed on Render.com (free tier).
"""

import os
from datetime import date, datetime, timedelta, timezone
from flask import Flask, jsonify, request
from flask_cors import CORS
from garminconnect import Garmin

from strava import create_blueprint

app = Flask(__name__)

# Allow requests from your frontend (GitHub Pages + localhost)
ALLOWED_ORIGINS = [
    "http://localhost:5173",
    "http://localhost:4173",
    "https://kuppast.github.io",
    "https://www.whyshock.com",
    "https://whyshock.com",
]
CORS(app, origins=ALLOWED_ORIGINS)
app.register_blueprint(create_blueprint(ALLOWED_ORIGINS))


def client_today(body):
    """The caller's local date. The server runs in UTC, so date.today() is a day behind for users east of UTC
    after their local midnight (for India, until 05:30). Accept the browser's date if it is within a day of UTC."""
    server = datetime.now(timezone.utc).date()
    raw = body.get("today")
    try:
        d = date.fromisoformat(str(raw)[:10]) if raw else None
    except ValueError:
        d = None
    if d and abs((d - server).days) <= 1:
        return d
    return server


def iso_utc(ms):
    """Garmin epoch milliseconds -> ISO 8601 with an explicit UTC offset, so the browser converts to local time."""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def gmt_string_to_iso(value):
    """Garmin '...TimestampGMT' strings carry no zone marker; mark them as UTC."""
    if isinstance(value, (int, float)):
        return iso_utc(value)
    text = str(value).strip().replace(" ", "T")
    if text.endswith("Z") or "+" in text[10:] or text[10:].count("-") > 0:
        return text
    return text + "Z"


VO2_LOOKBACK_DAYS = 90


def num(*values):
    """First value that is a real number (0 counts; booleans and None do not)."""
    for v in values:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return v
    return None


def pick(sources, *keys):
    """First number found under any of `keys` in the dicts of `sources`, checked in order."""
    for src in sources:
        if isinstance(src, dict):
            v = num(*(src.get(k) for k in keys))
            if v is not None:
                return v
    return None


def vo2_by_date(max_metrics):
    """{date: VO2 max} from /metrics-service/metrics/maxmet/daily rows (running VO2 max under 'generic')."""
    out = {}
    rows = max_metrics if isinstance(max_metrics, list) else [max_metrics]
    for r in rows:
        if not isinstance(r, dict):
            continue
        gen = r.get("generic") if isinstance(r.get("generic"), dict) else {}
        day = gen.get("calendarDate") or r.get("calendarDate")
        v = num(gen.get("vo2MaxValue"), gen.get("vo2MaxPreciseValue"))
        if isinstance(day, str) and v:
            out[day[:10]] = round(v)
    return out


def activity_metrics(activity):
    """Extra metrics for one activity. get_activity() nests them in summaryDTO; list items keep them at the top level."""
    if not isinstance(activity, dict):
        return {}
    src = [activity.get("summaryDTO"), activity]
    return {
        "maxSpeed": pick(src, "maxSpeed"),
        "avgSpeed": pick(src, "averageSpeed"),
        "movingDuration": pick(src, "movingDuration"),
        "elapsedDuration": pick(src, "elapsedDuration", "duration"),
        "avgCadence": pick(src, "averageRunCadence", "averageRunningCadenceInStepsPerMinute", "averageBikeCadence", "averageBikingCadenceInRevPerMinute"),
        "maxCadence": pick(src, "maxRunCadence", "maxRunningCadenceInStepsPerMinute", "maxBikeCadence", "maxBikingCadenceInRevPerMinute"),
        "aerobicTE": pick(src, "trainingEffect", "aerobicTrainingEffect"),
        "anaerobicTE": pick(src, "anaerobicTrainingEffect"),
        "trainingLoad": pick(src, "activityTrainingLoad"),
        "elevationGain": pick(src, "elevationGain"),
        "elevationLoss": pick(src, "elevationLoss"),
        "minElevation": pick(src, "minElevation"),
        "maxElevation": pick(src, "maxElevation"),
        "avgPower": pick(src, "averagePower", "avgPower"),
        "maxPower": pick(src, "maxPower"),
        "normPower": pick(src, "normalizedPower", "normPower"),
        "strideLength": pick(src, "strideLength", "avgStrideLength"),
        "avgTempC": pick(src, "averageTemperature"),
        "vo2MaxValue": pick(src, "vO2MaxValue", "vo2MaxValue"),
    }


def body_battery_series(bb_data):
    """Readings from get_body_battery(): each day has bodyBatteryValuesArray rows of [timestamp_ms, ..., level].
    The level column is found through the descriptor list when Garmin sends one."""
    out = []
    if not isinstance(bb_data, list):
        return out
    for day in bb_data:
        if not isinstance(day, dict):
            continue
        rows = day.get("bodyBatteryValuesArray") or []
        level_idx = None
        for desc in day.get("bodyBatteryValueDescriptorDTOList") or day.get("bodyBatteryValueDescriptorsDTOList") or []:
            key = str(desc.get("bodyBatteryValueDescriptorKey", ""))
            if "level" in key.lower():
                level_idx = desc.get("bodyBatteryValueDescriptorIndex")
        for row in rows:
            if not isinstance(row, (list, tuple)) or len(row) < 2 or not row[0]:
                continue
            idx = level_idx if isinstance(level_idx, int) and level_idx < len(row) else (2 if len(row) >= 3 else 1)
            val = row[idx]
            if isinstance(val, (int, float)) and val >= 0:
                out.append({"time": iso_utc(row[0]), "value": val})
    out.sort(key=lambda r: r["time"])
    return out


def downsample(rows, limit=400):
    """Keep at most `limit` evenly spaced rows (always the last one)."""
    if len(rows) <= limit:
        return rows
    step = len(rows) / limit
    out = [rows[int(i * step)] for i in range(limit)]
    out[-1] = rows[-1]
    return out


def garmin_streams(details):
    """Time series from get_activity_details(): metricDescriptors name the columns of activityDetailMetrics."""
    if not isinstance(details, dict):
        return None
    idx = {}
    for d in details.get("metricDescriptors") or []:
        if isinstance(d, dict) and d.get("key") is not None:
            idx[d["key"]] = d.get("metricsIndex")
    rows = [r.get("metrics") for r in details.get("activityDetailMetrics") or [] if isinstance(r, dict) and isinstance(r.get("metrics"), list)]
    if not rows or "sumDuration" not in idx:
        return None

    def col(row, *keys, scale=1):
        for k in keys:
            i = idx.get(k)
            if isinstance(i, int) and i < len(row) and isinstance(row[i], (int, float)):
                return row[i] * scale
        return None

    out = []
    for row in rows:
        t = col(row, "sumDuration")
        if t is None:
            continue
        cad = col(row, "directDoubleCadence")
        if cad is None:
            cad = col(row, "directRunCadence", scale=2)
        if cad is None:
            cad = col(row, "directBikeCadence")
        out.append({
            "t": round(t),
            "d": col(row, "sumDistance"),
            "hr": col(row, "directHeartRate"),
            "v": col(row, "directSpeed"),
            "el": col(row, "directElevation"),
            "cad": cad,
        })
    return downsample(out) if out else None


@app.route("/")
def index():
    return jsonify({
        "service": "Garmin Fitness Dashboard API",
        "status": "ok",
        "endpoints": ["/api/sync", "/api/strava/authorize", "/api/strava/sync"],
    })


@app.route("/api/health")
def health():
    return jsonify({"status": "ok"})


@app.route("/api/sync", methods=["POST"])
def sync():
    """
    Accepts Garmin credentials, fetches data, returns JSON.
    Credentials are NOT stored — used only for this request.

    Request body: { "email": "...", "password": "...", "days": 14, "today": "YYYY-MM-DD" (caller's local date) }
    """
    body = request.get_json()
    if not body:
        return jsonify({"error": "Missing request body"}), 400

    email = body.get("email")
    password = body.get("password")
    days = body.get("days", 14)

    if not email or not password:
        return jsonify({"error": "Email and password are required"}), 400

    try:
        # Login to Garmin Connect
        client = Garmin(email, password)
        client.login()

        # Fetch daily summaries
        daily_summaries = []
        today = client_today(body)

        for i in range(days):
            d = today - timedelta(days=i)
            date_str = d.isoformat()
            try:
                stats = client.get_stats(date_str)
                summary = {
                    "date": date_str,
                    "steps": stats.get("totalSteps", 0) or 0,
                    "restingHeartRate": stats.get("restingHeartRate"),
                    "stressLevel": stats.get("averageStressLevel"),
                    # Most recent reading: the current level today, the end-of-day level for past days.
                    "bodyBattery": num(stats.get("bodyBatteryMostRecentValue"), stats.get("bodyBatteryHighestValue")),
                    # The day's peak (usually the wake-up charge) and low.
                    "bodyBatteryHigh": num(stats.get("bodyBatteryHighestValue")),
                    "bodyBatteryLow": num(stats.get("bodyBatteryLowestValue")),
                    "respirationRate": num(stats.get("averageRespirationValue")),
                    "vo2Max": num(stats.get("vo2MaxValue")),
                    "calories": stats.get("totalKilocalories") or stats.get("activeKilocalories"),
                    "intensity": stats.get("intensityMinutesGoal"),
                }

                # Sleep
                try:
                    sleep = client.get_sleep_data(date_str)
                    if sleep and "dailySleepDTO" in sleep:
                        dto = sleep["dailySleepDTO"]
                        secs = dto.get("sleepTimeSeconds")
                        if secs:
                            summary["sleepDuration"] = secs // 60
                        deep = (dto.get("deepSleepSeconds") or 0) // 60
                        light = (dto.get("lightSleepSeconds") or 0) // 60
                        rem = (dto.get("remSleepSeconds") or 0) // 60
                        awake = (dto.get("awakeSleepSeconds") or 0) // 60
                        if deep or light or rem or awake:
                            summary["sleepStages"] = {
                                "deep": deep, "light": light,
                                "rem": rem, "awake": awake,
                            }
                        # Overnight average breathing rate; the daily stats do not carry one.
                        resp = num(dto.get("averageRespirationValue"))
                        if resp:
                            summary["respirationRate"] = resp
                except Exception:
                    pass

                daily_summaries.append(summary)
            except Exception:
                pass

        # Fetch detailed time-series data for the most recent day
        daily_details = {}
        try:
            latest_date = today.isoformat()

            # Heart rate timeline
            hr_data = client.get_heart_rates(latest_date)
            hr_timeline = []
            if hr_data and "heartRateValues" in hr_data:
                for entry in hr_data["heartRateValues"]:
                    if entry and len(entry) >= 2 and entry[1] and entry[1] > 0:
                        # entry[0] is timestamp in ms, entry[1] is HR value
                        ts = entry[0]
                        if ts:
                            hr_timeline.append({"time": iso_utc(ts), "value": entry[1]})

            # Stress timeline
            stress_data = client.get_stress_data(latest_date)
            stress_timeline = []
            if stress_data and "stressValuesArray" in stress_data:
                for entry in stress_data["stressValuesArray"]:
                    if entry and len(entry) >= 2 and entry[1] and entry[1] > 0:
                        ts = entry[0]
                        if ts:
                            stress_timeline.append({"time": iso_utc(ts), "value": entry[1]})

            # Body battery timeline. The daily stress payload carries readings every few minutes;
            # the body battery report has only a handful of event points, so it is the fallback.
            bb_timeline = body_battery_series([stress_data] if isinstance(stress_data, dict) else [])
            bb_data = None
            if len(bb_timeline) < 12:
                try:
                    bb_data = client.get_body_battery(latest_date)
                    report = body_battery_series(bb_data)
                    if len(report) > len(bb_timeline):
                        bb_timeline = report
                except Exception:
                    pass
            if not bb_timeline and isinstance(bb_data, list):
                # Older payloads without a values array: one point per day at its GMT start.
                for entry in bb_data:
                    if isinstance(entry, dict):
                        ts = entry.get("startTimestampGMT")
                        val = entry.get("bodyBatteryLevel")
                        if ts and isinstance(val, (int, float)):
                            bb_timeline.append({"time": gmt_string_to_iso(ts), "value": val})

            if hr_timeline or stress_timeline or bb_timeline:
                daily_details[latest_date] = {
                    "heartRates": hr_timeline,
                    "stressReadings": stress_timeline,
                    "bodyBatteryReadings": bb_timeline,
                }
        except Exception:
            pass

        # VO2 max history in one call (daily stats do not include it). Garmin only records a value on days
        # with a qualifying run, so look back 90 days even when the sync window is a single day.
        vo2 = {}
        try:
            start = (today - timedelta(days=max(days, VO2_LOOKBACK_DAYS) - 1)).isoformat()
            vo2 = vo2_by_date(client.connectapi(f"/metrics-service/metrics/maxmet/daily/{start}/{today.isoformat()}"))
        except Exception:
            vo2 = {}

        # Fetch activities
        activities = []
        try:
            raw = client.get_activities(0, 30)
            for act in raw:
                # Runs carry the VO2 max estimate Garmin made from them; use it for days the range call missed.
                act_vo2 = num(act.get("vO2MaxValue"))
                act_day = str(act.get("startTimeLocal") or "")[:10]
                if act_vo2 and act_day and act_day not in vo2:
                    vo2[act_day] = round(act_vo2)
                type_key = (act.get("activityType") or {}).get("typeKey", "")
                activity_type = map_type(type_key)
                activities.append({
                    "activityId": str(act.get("activityId", "")),
                    "activityType": activity_type,
                    "activityName": act.get("activityName", ""),
                    "startTime": act.get("startTimeLocal", "") or act.get("startTimeGMT", ""),
                    "startTimeGMT": act.get("startTimeGMT"),
                    "duration": act.get("duration", 0) or 0,
                    "distance": act.get("distance"),
                    "calories": act.get("calories"),
                    "averageHR": act.get("averageHR"),
                    "maxHR": act.get("maxHR"),
                    "elevationGain": act.get("elevationGain"),
                    "hasGPS": act.get("hasPolyline", False),
                    "elapsedTime": pick([act], "elapsedDuration"),
                    "maxSpeed": pick([act], "maxSpeed"),
                    "avgCadence": pick([act], "averageRunningCadenceInStepsPerMinute", "averageBikingCadenceInRevPerMinute"),
                    "avgPower": pick([act], "avgPower"),
                    "weightedPower": pick([act], "normPower"),
                    "workoutType": "race" if ((act.get("eventType") or {}).get("typeKey") == "race") else None,
                    "prCount": 1 if act.get("pr") is True else None,
                })
        except Exception:
            pass

        for s in daily_summaries:
            if s.get("vo2Max") is None and s["date"] in vo2:
                s["vo2Max"] = vo2[s["date"]]

        # Profile
        display_name = None
        try:
            display_name = client.get_full_name()
        except Exception:
            pass

        return jsonify({
            "success": True,
            "data": {
                "dailySummaries": daily_summaries,
                "vo2MaxHistory": [{"date": d, "value": v} for d, v in sorted(vo2.items())],
                "dailyDetails": daily_details,
                "activities": activities,
                "displayName": display_name or "Garmin User",
            }
        })

    except Exception as e:
        msg = str(e)
        if "401" in msg or "credentials" in msg.lower() or "login" in msg.lower():
            return jsonify({
                "error": "auth_failed",
                "message": "Invalid email or password. Please check your Garmin Connect credentials."
            }), 401
        return jsonify({
            "error": "sync_failed",
            "message": f"Failed to sync: {msg}"
        }), 500


@app.route("/api/activity/<activity_id>/route", methods=["POST"])
def get_activity_route(activity_id):
    """
    Fetches GPS route + detailed metrics for a specific activity.
    Returns decoded lat/lon coordinates plus splits, HR zones, training effect.
    """
    body = request.get_json()
    if not body:
        return jsonify({"error": "Missing request body"}), 400

    email = body.get("email")
    password = body.get("password")

    if not email or not password:
        return jsonify({"error": "Email and password are required"}), 400

    try:
        client = Garmin(email, password)
        client.login()

        # Get full activity summary (has training effect, max speed, etc.)
        activity_summary = None
        try:
            activity_summary = client.get_activity(activity_id)
        except Exception:
            pass

        # Get activity details (has geoPolylineDTO)
        details = None
        try:
            details = client.get_activity_details(activity_id)
        except Exception:
            pass

        # Get splits/laps
        splits = []
        try:
            splits_data = client.get_activity_splits(activity_id)
            if splits_data and "lapDTOs" in splits_data:
                for i, lap in enumerate(splits_data["lapDTOs"]):
                    splits.append({
                        "index": i + 1,
                        "distance": lap.get("distance", 0),
                        "duration": lap.get("duration", 0) or lap.get("movingDuration", 0),
                        "avgHR": lap.get("averageHR"),
                        "maxHR": lap.get("maxHR"),
                        "avgSpeed": lap.get("averageSpeed"),
                        "maxSpeed": lap.get("maxSpeed"),
                        "calories": lap.get("calories"),
                        "elevationGain": lap.get("elevationGain"),
                    })
        except Exception:
            pass

        # Get HR zones
        hr_zones = []
        try:
            hr_data = client.get_activity_hr_in_timezones(activity_id)
            if hr_data and isinstance(hr_data, list):
                for i, zone in enumerate(hr_data):
                    hr_zones.append({
                        "zone": i + 1,
                        "minHR": zone.get("zoneLowBoundary", 0),
                        "maxHR": zone.get("zoneHighBoundary", 0),
                        "timeInZone": zone.get("secsInZone", 0),
                    })
        except Exception:
            pass

        # Extract GPS route
        gps_route = []
        if details and isinstance(details, dict):
            geo_polyline = details.get("geoPolylineDTO")
            if geo_polyline and isinstance(geo_polyline, dict):
                polyline_points = geo_polyline.get("polyline", [])
                if polyline_points and isinstance(polyline_points, list):
                    for point in polyline_points:
                        if isinstance(point, dict) and point.get("lat") is not None and point.get("lon") is not None:
                            gps_route.append({
                                "lat": point["lat"],
                                "lon": point["lon"],
                                "elevation": point.get("altitude"),
                            })

        # Extra metrics (training effect, cadence, power…) from the activity summary
        extra_metrics = activity_metrics(activity_summary)

        return jsonify({
            "activityId": activity_id,
            "gpsRoute": gps_route,
            "pointCount": len(gps_route),
            "splits": splits,
            "hrZones": hr_zones,
            "metrics": extra_metrics,
            "streams": garmin_streams(details),
        })

    except Exception as e:
        return jsonify({
            "error": "route_fetch_failed",
            "message": str(e),
        }), 500


def map_type(key: str) -> str:
    k = key.lower()
    if "run" in k: return "running"
    if "cycl" in k or "bik" in k: return "cycling"
    if "swim" in k: return "swimming"
    if "walk" in k: return "walking"
    if "hik" in k: return "hiking"
    if "strength" in k: return "strength_training"
    if "yoga" in k: return "yoga"
    return "other"


if __name__ == "__main__":
    # Local runs only. Render starts the app with gunicorn (see render.yaml), not this block.
    port = int(os.environ.get("PORT", 5000))
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=port)
