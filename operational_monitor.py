"""Official LPC river forecasts, county WPC ERO, and NWS hourly timing.

Source failures never become zero risk. Baselines advance only after delivery.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import re
from zoneinfo import ZoneInfo
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from shapely.geometry import shape
from qpf_monitor import county, features, PROJECT
from shapely.ops import transform

LOCAL = ZoneInfo("America/Denver")
RIVERS = {"drgc2": "Animas at Durango", "vnbc2": "Vallecito Creek",
          "lpac2": "Los Pinos above Vallecito", "lpvc2": "Los Pinos below Vallecito",
          "lphc2": "La Plata at Hesperus", "fric2": "Florida above Lemon",
          "frvc2": "Florida below Lemon"}
OBSERVED_ONLY_RIVERS = {"fric2"}
DOWNSTREAM_DAM_GAUGES = {"lpvc2", "frvc2"}
NEAR_ACTION_FEET = 0.5
HIGH_STORAGE_PCT = 90
DAM_ALERT_STAGES = ("near action", "action", "minor", "moderate", "major")
TOWNS = {"Durango": (37.2753, -107.8801), "Bayfield": (37.2256, -107.5981),
         "Ignacio": (37.115, -107.633)}
ERO = "https://mapservices.weather.noaa.gov/vector/rest/services/hazards/wpc_precip_hazards/MapServer"
LEVELS = {0: "None", 1: "Marginal", 2: "Slight", 3: "Moderate", 4: "High"}
RESERVOIRS = {
    "vallecito": {"name": "Vallecito", "site_id": 933, "capacity_af": 129700},
    "lemon": {"name": "Lemon", "site_id": 934, "capacity_af": 40146},
}
USBR_40_DAY = "https://www.usbr.gov/rsvrWater/rsv40Day.html?reservoirtype=Reservoir&siteid={}"

def dt(value):
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)

def stamp(value):
    return dt(value).astimezone(LOCAL).strftime("%a %-m/%-d %-I %p")

def get(url):
    session = requests.Session()
    session.headers["User-Agent"] = "LaPlata-Operational-Monitor/1.0"
    session.mount("https://", HTTPAdapter(max_retries=Retry(
        total=2, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504))))
    with session:
        response = session.get(url, timeout=30)
        response.raise_for_status()
        return response.json()

def reservoir(key, now):
    """Latest provisional USBR storage, inflow and release for an LPC reservoir."""
    config = RESERVOIRS[key]
    response = requests.get(
        USBR_40_DAY.format(config["site_id"]),
        headers={"User-Agent": "LaPlata-Operational-Monitor/1.0"}, timeout=30)
    response.raise_for_status()
    body = re.search(r"<tbody>(.*?)</tbody>", response.text, re.S | re.I)
    if not body:
        raise ValueError("USBR reservoir table unavailable")
    row = re.search(r"<tr>(.*?)</tr>", body.group(1), re.S | re.I)
    if not row:
        raise ValueError("USBR reservoir row unavailable")
    cells = [re.sub(r"<[^>]+>", "", value).strip()
             for value in re.findall(r"<td[^>]*>(.*?)</td>", row.group(1), re.S | re.I)]
    if len(cells) != 5:
        raise ValueError("unexpected USBR reservoir table")
    measured = datetime.strptime(cells[0], "%d-%b-%Y").replace(tzinfo=LOCAL).astimezone(timezone.utc)
    if now - measured > timedelta(hours=72):
        raise ValueError("stale USBR reservoir operations")
    storage, inflow, release = (round(float(cells[index])) for index in (2, 3, 4))
    capacity = config["capacity_af"]
    return {
        "name": config["name"], "time": measured.isoformat(),
        "storage_af": storage, "capacity_af": capacity,
        "percent_full": round(storage / capacity * 100),
        "headroom_af": max(0, capacity - storage),
        "inflow_cfs": inflow, "release_cfs": release,
        "provisional": True,
    }

def stage_category(metadata, stage, near_action=False):
    categories = metadata.get("flood", {}).get("categories", {})
    category = "undefined" if all((v.get("stage") or -9999) < 0 for v in categories.values()) else "below action"
    for label in ("action", "minor", "moderate", "major"):
        threshold = categories.get(label, {}).get("stage")
        if stage is not None and threshold is not None and threshold >= 0 and stage >= threshold:
            category = label
    action = categories.get("action", {}).get("stage")
    if (near_action and category == "below action" and stage is not None
            and action is not None and action >= 0 and 0 < action-stage <= NEAR_ACTION_FEET):
        return "near action"
    return category

def observed_river(metadata, series, now, near_action=False):
    observed = series.get("observed") or {}
    unit = observed.get("secondaryUnits")
    if unit not in ("kcfs", "cfs"):
        raise ValueError("unknown observed river flow units")
    rows = [r for r in observed.get("data", []) if r.get("secondary") is not None and r["secondary"] >= 0
            and dt(r["validTime"]) <= now]
    if not rows:
        raise ValueError("no river observation")
    latest = max(rows, key=lambda r: dt(r["validTime"]))
    if now - dt(latest["validTime"]) > timedelta(hours=6):
        raise ValueError("stale river observation")
    flow = latest["secondary"] * (1000 if unit == "kcfs" else 1)
    stage = latest.get("primary") if observed.get("primaryUnits") == "ft" else None
    return {"cfs": round(flow), "time": latest["validTime"],
            "category": stage_category(metadata, stage, near_action), "stage_ft": stage,
            "issued": observed.get("issuedTime") or latest["validTime"],
            "at_horizon": False, "observed": True}

def post_forecast_drop(series, issued, now):
    """Identify a sustained observed drop after forecast issuance, not a forecast rise."""
    observed = series.get("observed") or {}
    unit = observed.get("secondaryUnits")
    if unit not in ("kcfs", "cfs"):
        return None
    issue = dt(issued)
    scale = 1000 if unit == "kcfs" else 1
    rows = sorted((dt(row["validTime"]), round(row["secondary"] * scale))
                  for row in observed.get("data", [])
                  if row.get("secondary") is not None and row["secondary"] >= 0
                  and issue - timedelta(hours=6) <= dt(row["validTime"]) <= now)
    before = [row for row in rows if row[0] <= issue]
    after = [row for row in rows if row[0] > issue]
    if not before or not after:
        return None
    reference = before[-1][1]
    cutoff = reference - max(100, reference * .20)
    latest, flow = after[-1]
    if flow > cutoff or now - latest > timedelta(hours=6):
        return None
    start = latest
    for when, value in reversed(after):
        if value > cutoff or start - when > timedelta(hours=1):
            break
        start = when
    if latest - start < timedelta(minutes=30):
        return None
    return {"from_cfs": reference, "to_cfs": flow, "start": start.isoformat(),
            "time": latest.isoformat()}


def river(gauge, now):
    url = "https://api.water.noaa.gov/nwps/v1/gauges/" + gauge
    metadata, series = get(url), get(url + "/stageflow")
    forecast = series.get("forecast") or {}
    near_action = gauge in DOWNSTREAM_DAM_GAUGES

    def observation_without_forecast(reason):
        try:
            observation = observed_river(metadata, series, now, near_action)
        except ValueError as exc:
            raise ValueError(f"{reason}; {exc}") from exc
        observation["forecast_unavailable"] = reason
        return observation

    issued = forecast.get("issuedTime")
    if not issued or issued.startswith("0001-"):
        if gauge in OBSERVED_ONLY_RIVERS:
            return observed_river(metadata, series, now, near_action)
        return observation_without_forecast("no river forecast")
    if now - dt(issued) > timedelta(hours=36):
        return observation_without_forecast("stale river forecast")
    unit = forecast.get("secondaryUnits")
    if unit not in ("kcfs", "cfs"):
        return observation_without_forecast("unknown forecast river flow units")
    rows = [r for r in forecast.get("data", []) if now <= dt(r["validTime"]) <= now + timedelta(days=7)
            and r.get("secondary") is not None and r["secondary"] >= 0]
    if not rows:
        return observation_without_forecast("no future river forecast")
    peak = max(rows, key=lambda r: r["secondary"])
    if near_action and forecast.get("primaryUnits") == "ft":
        stage_rows = [row for row in rows
                      if stage_category(metadata, row.get("primary"), True) in DAM_ALERT_STAGES]
        if stage_rows:
            peak = max(stage_rows, key=lambda row: row["primary"])
    flow = peak["secondary"] * (1000 if unit == "kcfs" else 1)
    stage = peak.get("primary") if forecast.get("primaryUnits") == "ft" else None
    category = stage_category(metadata, stage, near_action)
    baseline = {}
    try:
        observation = observed_river(metadata, series, now, near_action)
        baseline = {"baseline_cfs": observation["cfs"], "baseline_time": observation["time"],
                    "baseline_category": observation["category"], "baseline_source": "observed"}
        if near_action:
            baseline["baseline_stage_ft"] = observation["stage_ft"]
        drop = post_forecast_drop(series, issued, now)
        if drop:
            baseline["post_forecast_drop"] = drop
    except ValueError:
        first = min(rows, key=lambda r: dt(r["validTime"]))
        if dt(first["validTime"]) - now <= timedelta(hours=6):
            baseline = {"baseline_cfs": first["secondary"] * (1000 if unit == "kcfs" else 1),
                        "baseline_time": first["validTime"], "baseline_source": "near-term forecast"}
    hazard = any(stage_category(metadata, row.get("primary")) in ("action", "minor", "moderate", "major")
                 for row in rows) if forecast.get("primaryUnits") == "ft" else False
    return {"cfs": round(flow), "time": peak["validTime"], "category": category, "stage_ft": stage,
            "issued": forecast["issuedTime"], "at_horizon": peak is rows[-1], "observed": False,
            "forecast_hazard": hazard, **baseline}

def hourly_phase(period):
    """Use explicit NWS wording only; generic 'showers' do not identify phase."""
    text=(period.get("shortForecast") or "").lower()
    if any(word in text for word in ("freezing rain", "freezing drizzle", "sleet", "wintry mix")):
        return "wintry mix"
    snow="snow" in text
    rain=any(word in text for word in ("rain", "drizzle"))
    if snow and rain:
        return "rain or snow"
    return "snow" if snow else "rain" if rain else None

def timing_window(periods, now):
    """Next sustained >=50% hourly precipitation window; bridge gaps <=6h."""
    periods = sorted([p for p in periods if dt(p["endTime"]) > now], key=lambda p: p["startTime"])
    if not periods:
        raise ValueError("no future NWS hourly periods")
    groups = []
    for p in periods:
        probability = p.get("probabilityOfPrecipitation", {}).get("value")
        if probability is None:
            raise ValueError("missing hourly precipitation probability")
        if probability < 50:
            continue
        if not groups or dt(p["startTime"]) - dt(groups[-1][-1]["endTime"]) > timedelta(hours=6):
            groups.append([])
        groups[-1].append(p)
    for group in groups:
        if len(group) >= 6:
            window={"start": group[0]["startTime"], "end": group[-1]["endTime"],
                    "open_end": dt(group[-1]["endTime"]) >= dt(periods[-1]["endTime"])}
            phases=[hourly_phase(p) for p in group]
            if all(phases):
                kinds=set(phases)
                window["phase"]=("wintry mix possible" if "wintry mix" in kinds else
                                 phases[0] if len(kinds)==1 else "rain or snow")
            return window
    return None

def timing(town, now):
    lat, lon = TOWNS[town]
    point = get(f"https://api.weather.gov/points/{lat},{lon}")
    forecast = get(point["properties"]["forecastHourly"])["properties"]
    issued = forecast.get("updateTime") or forecast.get("generatedAt")
    if not issued or now - dt(issued) > timedelta(hours=24):
        raise ValueError("stale NWS hourly forecast")
    return {"window": timing_window(forecast["periods"], now), "issued": issued}

def outlook(day, boundary, now):
    xmin, ymin, xmax, ymax = boundary.bounds
    rows = features(f"{ERO}/{day}", {"where": "1=1", "geometry": f"{xmin},{ymin},{xmax},{ymax}",
        "geometryType": "esriGeometryEnvelope", "inSR": 4326, "outSR": 4326,
        "spatialRel": "esriSpatialRelIntersects", "outFields": "*", "returnGeometry": "true"})
    base = now.replace(hour=12, minute=0, second=0, microsecond=0)
    if now.hour < 12:
        base -= timedelta(days=1)
    start = base + timedelta(days=day)
    result = {"level": 0, "start": start.isoformat(), "end": (start + timedelta(days=1)).isoformat(), "issued": None}
    for row in rows:
        p = row["properties"]
        # Validate issue even when polygon only intersects the query envelope.
        issue = dt(p["issue_time"].replace(" ", "T") + "Z")
        if now - issue > timedelta(hours=36):
            raise ValueError("stale WPC excessive rainfall outlook")
        geom = shape(row["geometry"])
        if not geom.is_valid:
            geom = geom.buffer(0)
        if transform(PROJECT, geom.intersection(boundary)).area < 1_000_000:
            continue
        level = int(p["dn"])
        if level > result["level"]:
            result = {"level": level, "start": p["start_time"].replace(" ", "T") + "Z",
                      "end": p["end_time"].replace(" ", "T") + "Z", "issued": issue.isoformat()}
    return result

def local_alerts(boundary,now):
    rows=get("https://api.weather.gov/alerts/active?area=CO")["features"]
    result=[]
    for item in rows:
        p=item["properties"]
        event=p.get("event","")
        if not re.search(r'flood|winter|snow|blizzard|ice storm|avalanche',event,re.I): continue
        if p.get("status")!="Actual" or p.get("messageType") not in ("Alert","Update"): continue
        end=p.get("ends") or p.get("expires")
        if not end or min(dt(end),dt(p["expires"]))<=now or dt(p["sent"])>now: continue
        codes=p.get("geocode") or {}
        if item.get("geometry"):
            if not shape(item["geometry"]).intersection(boundary).area: continue
        elif not ({"COC067","COZ019","COZ022"}.intersection(codes.get("UGC",[]))
                  or "008067" in codes.get("SAME",[])): continue
        desc=p.get("description") or ""
        def section(label):
            match=re.search(r'(?:^|\n)\s*\*?\s*'+label+r'\s*\.{2,}\s*(.*?)(?=\n\s*\*|\n\s*\n|$)',desc,re.I|re.S)
            return ' '.join(match.group(1).split()) if match else ''
        where=section("WHERE").rstrip(".")
        impact=re.split(r'(?<=[.!?])\s+',section("IMPACTS?"))[0]
        tracking = []
        for value in (p.get("parameters") or {}).get("VTEC", []):
            match = re.search(r"/[A-Z]\.[A-Z]{3}\.([A-Z]{4}\.[A-Z]{2}\.[A-Z]\.[0-9]{4})\.", value)
            if match: tracking.append(match.group(1))
        result.append(dict(event=event,where=where if 0<len(where)<=90 else "parts of La Plata County",
                           tracking=sorted(set(tracking)), zones=sorted(codes.get("UGC", [])),
                           severity=p.get("severity"),
                           impact=impact if len(impact)<=125 else "",start=p.get("onset") or p["effective"],
                           end=end,issued=p["sent"],source=item.get("id")))
    return result

def local_discussion(now):
    base="https://api.weather.gov/products"
    rows=get(base+"/types/AFD/locations/GJT")["@graph"]
    if not rows: return None
    latest=max(rows,key=lambda r:dt(r["issuanceTime"]))
    if not timedelta(0)<=now-dt(latest["issuanceTime"])<=timedelta(hours=12): return None
    source=base+"/"+latest["id"]
    doc=get(source)
    if doc.get("issuingOffice") not in ("GJT","KGJT"): return None
    # Use a complete, locally scoped sentence from the forecast discussion.
    # GJT discussions cover a large area: reject mixed-geography sentences so
    # an LPC summary cannot inherit impacts for the Uintas, I-70 or northwest CO.
    nonlocal_places=(r'\b(?:eastern )?Uintas?\b|\b(?:northwest|northwestern|northern) '
                     r'Colorado\b|\bI-70 corridor\b|\bGrand Mesa\b|\bVail Pass\b|'
                     r'\bRabbit Ears\b|\bCraig\b|\bRifle\b')
    for section in re.split(r'\n\s*\.',doc.get("productText","")):
        if not re.match(r'(DISCUSSION|SHORT TERM|LONG TERM|KEY MESSAGES)\b',section,re.I): continue
        for sentence in re.split(r'(?<=[.!?])\s+', ' '.join(section.split())):
            if not (25<=len(sentence)<=200 and sentence.endswith('.')): continue
            if re.search(nonlocal_places,sentence,re.I): continue
            # Active alerts are collected separately with their exact local
            # geography, validity and impact. Do not restate alert boilerplate.
            if re.search(r'\b(?:advisory|advisories|warning|warnings|watch|watches)\b',sentence,re.I): continue
            if re.search(r'\b(Durango|Bayfield|Ignacio|La Plata County|southern San Juans|southwest San Juan Mountains|Coal Bank Pass|Molas Pass)\b',sentence,re.I) and re.search(r'\b(front|storm|showers|rain|snow|dry|moisture)\b',sentence,re.I):
                return dict(text=sentence.lstrip('- '),issued=doc["issuanceTime"],source=source)
    return None

def collect(now=None):
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    result = {"rivers": {}, "outlooks": {}, "timing": {}, "reservoirs": {}, "nws": {},
              "errors": [], "checked": now.isoformat()}
    jobs = {}
    with ThreadPoolExecutor(max_workers=10) as pool:
        jobs[pool.submit(local_discussion,now)]=("nws","discussion")
        for gauge in RIVERS:
            jobs[pool.submit(river, gauge, now)] = ("rivers", gauge)
        for town in TOWNS:
            jobs[pool.submit(timing, town, now)] = ("timing", town)
        for key in RESERVOIRS:
            jobs[pool.submit(reservoir, key, now)] = ("reservoirs", key)
        try:
            boundary = county()
            jobs[pool.submit(local_alerts,boundary,now)]=("nws","alerts")
            for day in range(5):
                jobs[pool.submit(outlook, day, boundary, now)] = ("outlooks", str(day))
        except Exception as exc:
            result["errors"].append("WPC county outlook: " + str(exc))
        for future, (source, key) in jobs.items():
            try:
                value = future.result()
                if source == "outlooks":
                    key = dt(value["end"]).isoformat()
                result[source][key] = value
                if source == "rivers" and value.get("forecast_unavailable"):
                    result["errors"].append(f"rivers/{key}: {value['forecast_unavailable']}; fresh observation retained")
            except Exception as exc:
                result["errors"].append(f"{source}/{key}: {exc}")
    return result

def warning_changes(current, previous, now):
    """Detect new warnings and winter weather advisories, not routine reissuances."""
    prior = previous.get("nws", {}).get("alerts", [])
    def norm(text):
        return " ".join(re.findall(r"\w+", (text or "").lower()))
    changes = []
    for alert in current.get("nws", {}).get("alerts", []):
        event=alert["event"].lower()
        if not (event.endswith("warning") or event=="winter weather advisory") or dt(alert["end"])<=now:
            continue
        tracking = set(alert.get("tracking", []))
        same_event = [
            old for old in prior if old["event"] == alert["event"]
            and dt(old["start"]) < dt(alert["end"]) and dt(alert["start"]) < dt(old["end"])
        ]
        tracked = [old for old in same_event if tracking.intersection(old.get("tracking", []))]
        matching = tracked or [old for old in same_event
                               if not tracking or not old.get("tracking")]
        def same_footprint(old):
            return (norm(alert["where"]) == norm(old["where"])
                    and set(alert.get("zones", [])) == set(old.get("zones", [])))
        unchanged = any(
            same_footprint(old)
            and old.get("severity") == alert.get("severity")
            and abs((dt(old["end"])-dt(alert["end"])).total_seconds()) < 3600
            and (max(dt(old["start"]),dt(alert["start"])) <= now
                 or abs((dt(old["start"])-dt(alert["start"])).total_seconds()) < 3600)
            for old in matching
        )
        if not unchanged:
            when = (f'from {stamp(alert["start"])} ' if dt(alert["start"]) > now else "")
            note=""
            if matching:
                old=max(matching,key=lambda item:dt(item["end"]))
                if dt(alert["end"])-dt(old["end"]) >= timedelta(hours=1):
                    note=f' (extended from {stamp(old["end"])})'
            changes.append(f'NWS warning: NWS {alert["event"]} for {alert["where"]} '
                           f'{when}through {stamp(alert["end"])}{note}.')
    return list(dict.fromkeys(changes))


def downstream_stage_changes(name, value, old):
    """Compare observed and forecast stages independently; missing isn't recovery."""
    changes = []
    levels = {"below action": 0, **{stage:i for i,stage in enumerate(DAM_ALERT_STAGES, 1)}}
    def observed_category(row):
        if row.get("observed"):
            return row.get("category") if row.get("stage_ft") is not None else None
        return row.get("baseline_category") if row.get("baseline_stage_ft") is not None else None
    for source, current, prior, when in (
        ("forecast", value.get("category") if not value.get("observed") and value.get("stage_ft") is not None else None,
         old.get("category") if not old.get("observed") and old.get("stage_ft") is not None else None, value.get("time")),
        ("observed", observed_category(value), observed_category(old),
         value.get("time") if value.get("observed") else value.get("baseline_time")),
    ):
        if current not in levels or not when or current == prior:
            continue
        if current in DAM_ALERT_STAGES or prior in DAM_ALERT_STAGES:
            if source == "forecast":
                changes.append(f"{name}: {prior or 'unflagged'}→{current}")
            elif not value.get("observed"):
                stage_names={"near action":"near action stage","action":"action stage","below action":"below the near-action band"}
                label=stage_names.get(current,current+" flood stage")
                changes.append(f"{name}: observed {label} at {stamp(when)}")
            else:
                changes.append(f"{name}: observed stage changed")
    return changes


def compare(current, previous, now):
    """Material changes relative to last delivered values, never last poll."""
    changes = warning_changes(current, previous, now)
    for gauge, value in current.get("rivers", {}).items():
        if gauge in DOWNSTREAM_DAM_GAUGES:
            changes.extend(downstream_stage_changes(RIVERS[gauge],value,previous.get("rivers", {}).get(gauge, {})))
            continue
        if value.get("observed"):
            continue
        old = previous.get("rivers", {}).get(gauge)
        name = RIVERS[gauge]
        drop = value.get("post_forecast_drop")
        old_drop = (old or {}).get("post_forecast_drop")
        if drop and (not old_drop or old_drop["start"] != drop["start"]):
            changes.append(f"{name}: observed flow fell from {drop['from_cfs']:,} to "
                           f"{drop['to_cfs']:,} cfs by {stamp(drop['time'])}.")
        if old is None:
            if value["category"] in ("action", "minor", "moderate", "major"):
                changes.append(f"{name}: new {value['category']} stage forecast")
            continue
        delta = value["cfs"] - old["cfs"]
        if value["category"] != old["category"] and value["category"] != "undefined":
            changes.append(f"{name}: {old['category']}→{value['category']}")
        elif (dt(old["time"]) >= now and dt(value["time"]) >= now
              and abs(delta) >= max(100, old["cfs"] * .20)):
            changes.append(f"{name} forecast {'increased' if delta > 0 else 'decreased'} {old['cfs']:,} to {value['cfs']:,} cfs")
        elif (dt(old["time"]) >= now and dt(value["time"]) >= now
              and value["cfs"] >= 500 and not value["at_horizon"] and not old["at_horizon"]
              and abs((dt(value["time"]) - dt(old["time"])).total_seconds()) >= 21600):
            changes.append(f"{name} peak timing: {stamp(old['time'])}→{stamp(value['time'])}")
    for key, value in current.get("outlooks", {}).items():
        if dt(value["end"]) <= now:
            continue
        old = previous.get("outlooks", {}).get(key)
        before = old["level"] if old else 0
        if before != value["level"]:
            label = (f"{'increased' if value['level'] > before else 'decreased'} {LEVELS[before]} to {LEVELS[value['level']]}"
                     if old else f"{LEVELS[value['level']]} (new monitored period)")
            changes.append(f"WPC risk in part of LPC: {label} | {stamp(value['start'])}–{stamp(value['end'])}")
    for town, value in current.get("timing", {}).items():
        if town not in previous.get("timing", {}):
            if value["window"]:
                w = value["window"]
                changes.append(f"{town}: NWS likely precipitation {stamp(w['start'])}–{stamp(w['end'])}")
            continue
        old = previous["timing"][town]["window"]
        new = value["window"]
        if old and dt(old["end"]) <= now:
            old = None
        if old and new:
            # Ignore onset moving forward merely because the event has begun.
            onset_shift = (dt(old["start"]) > now and dt(new["start"]) > now
                           and abs((dt(new["start"]) - dt(old["start"])).total_seconds()) >= 21600)
            end_shift = (not old["open_end"] and not new["open_end"]
                         and abs((dt(new["end"]) - dt(old["end"])).total_seconds()) >= 21600)
            if onset_shift or end_shift:
                changes.append(f"{town} NWS timing: {stamp(old['start'])}–{stamp(old['end'])} → "
                               f"{stamp(new['start'])}–{stamp(new['end'])}")
        elif bool(old) != bool(new):
            changes.append(f"{town}: NWS likely precipitation window {'added' if new else 'removed'}")
    for key, value in current.get("reservoirs", {}).items():
        old = previous.get("reservoirs", {}).get(key) or {}
        if value["percent_full"] >= HIGH_STORAGE_PCT and old.get("percent_full",0) < HIGH_STORAGE_PCT:
            changes.append(f"{value['name']} storage reached {value['percent_full']}%")
    return changes

def delivered_baseline(current, previous):
    baseline = {source: {**previous.get(source, {}), **current.get(source, {})}
                for source in ("rivers", "outlooks", "timing", "reservoirs")}
    # Keep the last delivered warnings when the alert request fails.
    baseline["nws"] = {**previous.get("nws", {})}
    if "alerts" in current.get("nws", {}):
        baseline["nws"]["alerts"] = current["nws"]["alerts"]
    # An observation is useful now but must not replace a forecast comparison
    # baseline merely because the forecast feed dropped out.
    for gauge, old in previous.get("rivers", {}).items():
        current_river = current.get("rivers", {}).get(gauge, {})
        if current_river.get("forecast_unavailable") and not old.get("observed"):
            baseline["rivers"][gauge] = old
        if gauge in DOWNSTREAM_DAM_GAUGES and current_river:
            # Keep the last valid observation independently of the forecast.
            observation = old
            value = current_river
            stage = value.get("stage_ft") if value.get("observed") else value.get("baseline_stage_ft")
            category = value.get("category") if value.get("observed") else value.get("baseline_category")
            if stage is not None and category in (*DAM_ALERT_STAGES, "below action"):
                observation = value
            target = dict(baseline["rivers"][gauge])
            if not target.get("observed"):
                for field in ("stage_ft", "category", "time", "cfs"):
                    key = "baseline_" + field
                    if observation.get("observed"):
                        target[key] = observation.get(field)
                    elif key in observation:
                        target[key] = observation[key]
            baseline["rivers"][gauge] = target
    return baseline

def message_lines(current, changes):
    lines = ["LPC weather | River / flood / timing update", *changes]
    for gauge, value in current.get("rivers", {}).items():
        if value.get("observed"):
            category = "" if value["category"] in ("undefined", "below action") else f" | {value['category']} stage"
            lines.append(f"{RIVERS[gauge]}: {value['cfs']:,} cfs observed {stamp(value['time'])}{category}; no current NWS forecast")
            continue
        suffix = "forecast maximum" if value["at_horizon"] else "forecast peak"
        category = "" if value["category"] in ("undefined", "below action") else f" | {value['category']} stage"
        lines.append(f"{RIVERS[gauge]}: {value['cfs']:,} cfs {stamp(value['time'])}{category} ({suffix})")
    lines.append("All times Mountain. River values are forecast peaks, not observations.")
    if current.get("rivers"):
        forecasts = [v for v in current["rivers"].values() if not v.get("observed")]
        if forecasts:
            issue = max(v["issued"] for v in forecasts)
            lines.append("Latest NOAA river issue: " + dt(issue).astimezone(LOCAL).strftime("%a %-m/%-d %-I:%M %p"))
    if current.get("timing"):
        lines.append("NWS timing = sustained ≥50% precipitation chance; not exact onset/end.")
    if current.get("errors"):
        lines.append("Some official data unavailable; prior risk retained. See run log.")
    return lines
