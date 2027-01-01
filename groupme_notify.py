"""GroupMe: executive weather summary plus only notable snow/river products."""
import argparse,json,os,re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
from groupme_text_audit import audit_send
from operational_monitor import collect, compare, delivered_baseline, OBSERVED_ONLY_RIVERS, RIVERS, LEVELS, stamp, dt, DOWNSTREAM_DAM_GAUGES, HIGH_STORAGE_PCT

WATCHED={"Vallecito":"09352900","Los Pinos":"09352800","Lemon":"09362750","Animas":"09361500","La Plata":"09365500"}
EASTERN=("Vallecito","Los Pinos","Lemon","Animas")
SOURCE="https://github.com/Matthew-Richardson/la-plata-qpf-monitor/blob/main/data/latest.md"

def normalize_snow_signature(rows):
    """Collapse nested WPC categories to the strongest one per day/threshold."""
    strongest={}
    for day,threshold,pct in rows:
        strongest[(day,threshold)]=max(strongest.get((day,threshold),0),pct)
    return sorted((day,threshold,pct) for (day,threshold),pct in strongest.items())

def snow_summary(snow):
    """Return the strongest mapped probability for each day/threshold."""
    return normalize_snow_signature(
        (day,row["threshold_in"],row["minimum_probability_pct"])
        for day,rows in snow.get("periods",{}).items() for row in rows)

def snow_direction(previous,current):
    """Describe whether mapped snow probabilities moved up, down, or both."""
    old={tuple(row[:-1]):row[-1] for row in previous}
    new={tuple(row[:-1]):row[-1] for row in current}
    moves=[]
    for key in old.keys() | new.keys():
        before=old.get(key,0); after=new.get(key,0)
        if after!=before: moves.append(1 if after>before else -1)
    if moves and all(move>0 for move in moves): return "increased"
    if moves and all(move<0 for move in moves): return "decreased"
    return "mixed"

def snow_elevation_summary(snow):
    rows=[]
    for day,bands in snow.get("elevation_bands",{}).items():
        for label,values in bands.items():
            strongest={}
            for row in values:
                threshold=row["threshold_in"]
                strongest[threshold]=max(strongest.get(threshold,0),row["minimum_probability_pct"])
            rows.extend((day,label,threshold,pct) for threshold,pct in strongest.items())
    return sorted(rows)

def snow_point_summary(snow):
    rows=[]
    for name,days in snow.get("point_probabilities",{}).items():
        for day,values in days.items():
            rows.extend((day,name,row["threshold_in"],row["minimum_probability_pct"]) for row in values)
    return sorted(rows)

def totals(r):
    return {"county":r["periods"]["Days 1-7"]["average_in"],
            **{name:r["gauge_catchments"][site]["periods"]["Days 1-7"]["average_in"] for name,site in WATCHED.items()}}

def essentially_no_moisture(report):
    """True only when the seven-day liquid/snow signal is negligible countywide."""
    if report.get("snow",{}).get("unavailable"):
        return False
    values=totals(report)
    return (values["county"]<0.10
            and report["periods"]["Days 1-7"]["max_in"]<0.25
            and all(values[name]<0.25 for name in WATCHED)
            and not snow_summary(report.get("snow",{})))

def wet_slot(now):
    return now.date().isoformat()+(" AM" if now.hour<12 else " PM")
def decide(report,state,force=False,now=None):
    now=(now or datetime.now(ZoneInfo("America/Denver"))).astimezone(ZoneInfo("America/Denver"))
    # Enforce quiet hours even for delayed scheduled runs and manual --force.
    # Retain the last delivered baseline so the next daytime forecast can alert.
    if not 6<=now.hour<21:
        return None,dict(state)
    t=totals(report)
    snow=report.get("snow",{})
    snow_signature=snow_summary(snow)
    snow_available=not snow.get("unavailable",False)
    snow_active=snow_available and bool(snow_signature)
    wet=t["county"]>=0.50 or any(t[n]>=1.00 for n in WATCHED) or snow_active
    dry=snow_available and t["county"]<0.25 and all(t[n]<0.50 for n in WATCHED) and not snow_active
    streak=(state.get("dry_streak",0)+1) if dry else 0
    previous=state.get("status","dry")
    status="wet" if wet else ("dry" if previous=="wet" and streak>=2 else previous)
    schema=report.get("area_schema","huc10-v1")
    baseline=state.get("last_alert_totals") or {}
    if state.get("qpf_area_schema")!=schema:
        # Preserve a valid county-to-county comparison while suppressing false
        # watershed changes during the one-time HUC10-to-gauge migration.
        baseline={"county":baseline["county"]} if "county" in baseline else {}
    changes=[(n,t[n]-baseline[n]) for n in t if n in baseline and abs(t[n]-baseline[n])>=0.25]
    reason=None
    previous_snow=normalize_snow_signature(state.get("snow_signature",[]))
    elevation_signature=snow_elevation_summary(snow)
    previous_elevation=sorted(tuple(row) for row in state.get("snow_elevation_signature",[]))
    point_signature=snow_point_summary(snow)
    previous_points=sorted(tuple(row) for row in state.get("snow_point_signature",[]))
    points_changed="snow_point_signature" in state and previous_points!=point_signature
    # Named-point probabilities drive the written GroupMe summary. Retain the
    # elevation-band signature only as a compatibility fallback for older
    # reports, so an unseen elevation-only change cannot create a point alert.
    elevation_changed=(not point_signature and "snow_elevation_signature" in state
                       and previous_elevation!=elevation_signature)
    snow_changed=snow_available and (previous_snow!=snow_signature or elevation_changed or points_changed)
    if status=="wet":
        if previous!="wet": reason="Wet pattern detected"
        elif dry: reason=None  # wait for second dry forecast before declaring pattern over
        elif snow_changed:
            direction=(snow_direction(previous_snow,snow_signature) if previous_snow!=snow_signature
                       else snow_direction(previous_points,point_signature) if points_changed
                       else snow_direction(previous_elevation,elevation_signature))
            reason=f"Snow guidance {direction}"
        elif changes:
            directions={"increased" if delta>0 else "decreased" for _,delta in changes}
            overall=next(iter(directions)) if len(directions)==1 else "mixed"
            details=", ".join(
                f"{'County' if name=='county' else name} "
                f"{'increased' if delta>0 else 'decreased'} {abs(delta):.2f}in"
                for name,delta in changes)
            reason=f"Material change — forecast {overall}: {details}"
    elif previous=="wet": reason=DRY_TRANSITION
    if force and not reason:
        reason="Manual status: "+("No material changes" if status=="wet" else "Dry pattern; monitoring continues")
    next_state={**state,"status":status,"dry_streak":streak,"qpf_area_schema":schema}
    if snow_available:
        next_state.update(snow_signature=[list(x) for x in snow_signature],
                          snow_point_signature=[list(x) for x in point_signature],
                          snow_elevation_signature=[list(x) for x in elevation_signature])
    if state.get("qpf_area_schema")!=schema and status=="wet":
        next_state["last_alert_totals"]=t
    if reason:
        next_state["last_sent_at"]=now.isoformat()
        if status=="wet": next_state["wet_update_slot"]=wet_slot(now)
        if "No material changes" in reason: next_state["unchanged_day"]=now.date().isoformat()
        next_state["last_alert_totals"]=t if status=="wet" else None
    return reason,next_state

def local_range(period):
    """Convert WPC UTC validity to La Plata County (America/Denver) time."""
    def convert(value):
        if isinstance(value, (int, float)):
            dt=datetime.fromtimestamp(value / (1000 if value > 1e11 else 1), timezone.utc)
        else:
            dt=datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt=dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ZoneInfo("America/Denver"))
    start,end=(convert(x) for x in period["valid_period"])
    a=start.strftime("%a %b %-d")
    b=end.strftime("%a %b %-d") if start.month!=end.month else end.strftime("%a %-d")
    return f"{a}–{b} ({start.strftime('%-I %p')}–{end.strftime('%-I %p')} local)"

def wpc_time(value):
    if isinstance(value,(int,float)):
        return datetime.fromtimestamp(value/(1000 if value>1e11 else 1),timezone.utc)
    when=datetime.fromisoformat(str(value).replace("Z","+00:00"))
    return when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)

def short_range(period,include_time=False):
    """Compact local date range for a phone notification."""
    start,end=(wpc_time(x).astimezone(ZoneInfo("America/Denver")) for x in period["valid_period"])
    if include_time:
        return f"{start.strftime('%a %-m/%-d %-I %p')}–{end.strftime('%a %-m/%-d %-I %p')}"
    return f"{start.strftime('%a %-m/%-d')}–{end.strftime('%a %-m/%-d')}"

def alert_heading(reason):
    if reason.startswith("Material change — forecast increased:"): return "LPC precipitation | Rain increased"
    if reason.startswith("Material change — forecast decreased:"): return "LPC precipitation | Rain decreased"
    if reason.startswith("Material change — forecast mixed:"): return "LPC precipitation | Rain mixed"
    if reason=="Snow guidance increased": return "LPC precipitation | Snow increased"
    if reason=="Snow guidance decreased": return "LPC precipitation | Snow decreased"
    if reason=="Snow guidance mixed": return "LPC precipitation | Snow mixed"
    return "LPC precipitation | "+reason

def change_line(reason):
    if not reason.startswith("Material change —") or ":" not in reason: return None
    detail=reason.split(":",1)[1].strip()
    return "Change: "+re.sub(r"(?<=\d)in\b",'"',detail)

def chance_label(pct,threshold):
    chance=f"{pct}%+" if pct>=70 else f"{pct}–{39 if pct==10 else 69}%"
    return f"{chance} for {threshold}+\""

def point_snow_lines(report):
    """Compact WPC point probabilities into one written line per forecast day."""
    snow=report.get("snow",{})
    points=snow.get("point_probabilities",{})
    if not points: return []
    labels={70:"H",40:"M",10:"S"}
    lines=['Snow | WPC point odds (24h, 5 AM–5 AM)',
           'H=70–100% | M=40–69% | S=10–39% | unlisted <10%']
    for day in ("Day 1","Day 2","Day 3"):
        if day not in report["periods"]: continue
        groups=[]
        for threshold in (4,8,12):
            categories=[]
            for pct in (70,40,10):
                names=[]
                for name,days in points.items():
                    rows={row["threshold_in"]:row["minimum_probability_pct"] for row in days.get(day,[])}
                    if rows.get(threshold,0)==pct: names.append(name)
                if names: categories.append(labels[pct]+' '+"/".join(names))
            if categories: groups.append(f'≥{threshold}\" '+", ".join(categories))
        if groups:
            lines.append(short_range(report["periods"][day])+': '+' | '.join(groups))
    return lines

def message(report,reason):
    p=report["periods"];t=totals(report)
    day123=sum(p[k]["average_in"] for k in ("Day 1","Day 2","Day 3"))
    first={"valid_period": [p["Day 1"]["valid_period"][0],p["Day 3"]["valid_period"][1]]}
    lines=[alert_heading(reason)]
    detail=change_line(reason)
    if detail: lines.append(detail)
    lines += [
        "Rain | "+short_range(p["Days 1-7"],include_time=True),
        f"County 7-day avg: {t['county']:.2f}\" (range {p['Days 1-7']['min_in']:.2f}–{p['Days 1-7']['max_in']:.2f}\")",
        f"Days 1–3 ({short_range(first)}): {day123:.2f}\" | Days 4–5 ({short_range(p['Days 4-5'])}): {p['Days 4-5']['average_in']:.2f}\" | Days 6–7 ({short_range(p['Days 6-7'])}): {p['Days 6-7']['average_in']:.2f}\"",
        "Gauge basins, 7-day avg: "+" | ".join(f"{n} {t[n]:.2f}\"" for n in WATCHED)]
    snow=report.get("snow",{})
    if "periods" in snow:
        if snow.get("active"):
            point_lines=point_snow_lines(report)
            bands=snow.get("elevation_bands",{})
            if point_lines:
                lines.extend(point_lines)
            elif bands:
                for day in snow["periods"]:
                    active=list(bands.get(day,{}).items())
                    if not any(rows for _,rows in active): continue
                    lines.append(f"Snow | {short_range(p[day])}")
                    for label,rows in active:
                        if not rows:
                            lines.append(label+': no mapped 10%+ chance of 4"+')
                            continue
                        strongest={}
                        for row in rows:
                            threshold=row["threshold_in"]
                            strongest[threshold]=max(strongest.get(threshold,0),row["minimum_probability_pct"])
                        lines.append(label+": "+"; ".join(chance_label(pct,threshold) for threshold,pct in sorted(strongest.items())))
            else:
                lines.append("Snow | strongest WPC chance in part of La Plata County")
                summary=snow_summary(snow)
                for day in snow["periods"]:
                    rows=[(threshold,pct) for d,threshold,pct in summary if d==day]
                    if rows: lines.append(f"{short_range(p[day])}: "+"; ".join(chance_label(pct,threshold) for threshold,pct in rows))
        else:
            lines.append("Snow | No mapped 10%+ chance of 4\"; lighter snow remains possible")
    return "\n".join(lines)

def active_outlook(operational,now):
    rows=[row for row in operational.get('outlooks',{}).values()
          if dt(row['end'])>now and row.get('level',0)>0]
    return max(rows,key=lambda row:(row['level'],-dt(row['start']).timestamp())) if rows else None

def local_daypart(value, onset=False):
    value=value.astimezone(ZoneInfo("America/Denver"))
    day=value.strftime("%A")
    hour=value.hour
    if hour<6: return f"early {day} morning"
    if hour<12: return f"{day} morning"
    if hour<(17 if onset else 18): return f"{day} afternoon"
    if hour<21: return f"{day} evening"
    return f"late {day} night"


def place_list(names):
    return names[0] if len(names)==1 else ", ".join(names[:-1])+" and "+names[-1]


def has_current_timing_change(town,changes):
    return any(change.startswith(f"{town} NWS timing:") or
               (change.startswith(f"{town}: NWS likely precipitation ")
                and not change.endswith("window removed")) for change in changes)


def timing_line(operational,now,changes=(),changed_only=False):
    windows=sorted(((town,value['window']) for town,value in operational.get('timing',{}).items()
                    if value.get('window') and dt(value['window']['end'])>now),
                   key=lambda item:dt(item[1]['start']))
    if not windows: return None
    # A change selects an event, not a list of towns: the published timing
    # must also include unchanged towns in that same overlapping window.
    events=[]
    end=None
    for town,row in windows:
        if end is None or dt(row['start'])>end:
            events.append([])
            end=dt(row['end'])
        else:
            end=max(end,dt(row['end']))
        events[-1].append((town,row))
    if changed_only:
        windows=[(town,row) for event in events
                 if any(has_current_timing_change(place,changes) for place,_ in event)
                 for town,row in event]
        if not windows: return None
    else:
        windows=events[0]
    groups={}
    included=[]
    for town,row in windows:
        phase=row.get('phase')
        if phase not in ('snow','rain','rain or snow','wintry mix possible'):
            phase='precipitation'
        start_label=local_daypart(dt(row['start']),onset=True)
        end_label=local_daypart(dt(row['end']))
        groups.setdefault((phase,start_label),{}).setdefault((end_label,row.get('open_end',False)),[]).append(town)
        included.append(town)
    updated={town for town in included if has_current_timing_change(town,changes)}
    lines=[]
    for (phase,starts),ends in groups.items():
        headline='Wintry mix possible' if phase=='wintry mix possible' else f'{phase.capitalize()} likely'
        if len(ends)==1:
            (until,open_end),towns=next(iter(ends.items()))
            if starts.startswith('early ') and starts.removeprefix('early ')==until:
                when=f'before dawn through {until}'
            else:
                when=starts if starts==until and not open_end else f'{starts} into {until}'
            lines.append(f"{headline} {when}{' or later' if open_end else ''} near {place_list(towns)}.")
        else:
            details=" and ".join(f"{until}{' or later' if open_end else ''} near {place_list(towns)}"
                                 for (until,open_end),towns in sorted(ends.items(),key=lambda pair:
                                     min(dt(row['end']) for town,row in windows if town in pair[1])))
            lines.append(f"{headline} {starts}, with the higher-chance window into {details}.")
    lead="NWS now shows: " if updated and updated==set(included) else "NWS: "
    return lead+" ".join(lines)


def official_snow_headline(report,now):
    """Lead with an official WPC high-end signal and its validity, not a model run."""
    snow=report.get('snow',{})
    bands=snow_elevation_summary(snow)
    for day in ('Day 1','Day 2','Day 3'):
        period=report['periods'].get(day)
        if not period or wpc_time(period['valid_period'][-1])<=now:
            continue
        for band,name in [('Above 9,000 ft','the high country'),
                          ('7,000–9,000 ft','the foothills'),('Below 7,000 ft','the valleys')]:
            odds=[(t,p) for d,b,t,p in bands if d==day and b==band and p>=40]
            if odds: break
        else:
            name='part of LPC'
            odds=[(t,p) for d,t,p in snow_summary(snow) if d==day and p>=10]
        if odds:
            t,p=max(odds,key=lambda row:(row[1]>=40,row[1],row[0]))
            chance=f'{p}%+' if p>=70 else f'{p}–{39 if p==10 else 69}%'
            area=name if name=='part of LPC' else 'parts of '+name
            return f'WPC: {chance} chance of {t}"+ snow in {area} ({short_range(period,include_time=True)}).'
    return None

def snow_trend(reason):
    match=re.fullmatch(r'Snow guidance (increased|decreased|mixed)',reason)
    if reason=='Wet pattern detected': return 'New snow signal'
    return match.group(1).capitalize() if match else 'No material change reported'

def terrain_snow_lines(report):
    snow=report.get('snow',{})
    terrain=('Below 7,000 ft','7,000–9,000 ft','Above 9,000 ft')
    bands=snow_elevation_summary(snow)
    lines=[]
    for day in ('Day 1','Day 2','Day 3'):
        profiles={}
        deep=[(p,name) for d,name,t,p in snow_point_summary(snow) if d==day and t==12 and p>=40]
        for band in terrain:
            odds=[(t,p) for d,b,t,p in bands if d==day and b==band and p>=10]
            if odds:
                main=max(odds,key=lambda pair:(pair[1]>=40,pair[0]))
                strong=max(odds,key=lambda pair:(pair[1],pair[0]))
                profile=tuple(sorted({main,strong}))
                profiles.setdefault(profile,[]).append(band)
        groups=[]
        for odds,names in profiles.items():
            label='7,000 ft and above' if names==list(terrain[1:]) else ' / '.join(names)
            groups.append(f'{label}: '+', '.join(chance_label(p,t) for t,p in odds)+' in some areas')
        # Highlight at most one named high-end exception per forecast window.
        if deep:
            p,name=max(deep)
            if not any((12,p) in odds for odds in profiles):
                groups.append(f'{name}: {chance_label(p,12)}')
        if not groups:
            county=[(t,p) for d,t,p in snow_summary(snow) if d==day]
            if county:
                t,p=max(county,key=lambda pair:(pair[1]>=40,pair[0]))
                groups.append(chance_label(p,t)+' in parts of the county')
        if groups:
            lines.append('WPC snowfall odds | '+short_range(report['periods'][day],include_time=True)+': '+' · '.join(groups))
    return lines

def snow_brief(report,reason,now,rrfs_ready=False,
               rrfs_directory=Path('data/rrfs-map'),rrfs_state=Path('data/rrfs_image_state.json')):
    """Official terrain probabilities with a clearly labeled RRFS scenario."""
    lines=[now.astimezone(ZoneInfo('America/Denver')).strftime('LPC SNOW | %a %-m/%-d, %-I:%M %p %Z'),
           'Trend (WPC): '+snow_trend(reason)+'.']
    if rrfs_ready:
        try:
            from rrfs_image import written_summary
            lines.append(written_summary(rrfs_directory,rrfs_state))
        except (FileNotFoundError,KeyError,TypeError,ValueError,json.JSONDecodeError) as exc:
            print('RRFS written summary unavailable:',exc)
            lines.append('RRFS model summary unavailable; no stale guidance substituted.')
    lines.extend(terrain_snow_lines(report))
    return '\n'.join(lines)

def brief_mode(report,operational,reason,changes,now):
    """Choose dry, storm-tracking, or monitor detail."""
    if essentially_no_moisture(report):
        return 'dry'
    outlook=active_outlook(operational,now)
    river_hazard=any(value.get('category') in ('action','minor','moderate','major')
                     or value.get('forecast_hazard')
                     for value in operational.get('rivers',{}).values())
    significant_change=any(
        ('increased' in change and (' cfs' in change or 'WPC risk' in change))
        or '→action' in change or '→minor' in change or '→moderate' in change or '→major' in change
        for change in changes)
    reservoir_concern=any(map(reservoir_signal,operational.get('reservoirs',{}).values()))
    day123=sum(report['periods'][name]['average_in'] for name in ('Day 1','Day 2','Day 3'))
    material_increase=reason.startswith('Material change — forecast increased:')
    if ((outlook and outlook['level']>=3) or river_hazard or significant_change
            or reservoir_concern or material_increase or day123>=1.50):
        return 'monitor'
    return 'storm tracking'

def weather_change(change):
    return change.startswith(('WPC risk','NWS warning:')) or bool(re.match(r'^[^:]+(?:: NWS likely precipitation| NWS timing:)',change))

def river_change_lines(changes):
    return [change for change in changes if not weather_change(change)]

STAGE_ALERTS={'near action','action','minor','moderate','major'}

def river_stage_signal(value):
    return (value.get('category') in STAGE_ALERTS or value.get('forecast_hazard')
            or value.get('baseline_category') in STAGE_ALERTS)

def river_signal(value,gauge=None):
    if river_stage_signal(value):
        return True
    if gauge in DOWNSTREAM_DAM_GAUGES or value.get('post_forecast_drop'):
        return False
    baseline=value.get('baseline_cfs')
    return (not value.get('observed') and baseline is not None
            and value.get('cfs',0)-baseline >= max(100,baseline*.20))

def reservoir_signal(value):
    return value.get('percent_full',0)>=HIGH_STORAGE_PCT

def official_river_headline(operational):
    alerts=[]
    priority={'near action':0.5,'action':1,'minor':2,'moderate':3,'major':4}
    for gauge,value in operational.get('rivers',{}).items():
        name=RIVERS[gauge]
        category=value.get('category')
        if category in STAGE_ALERTS:
            when=stamp(value['time'])
            state=f'{category} stage' if category in {'near action','action'} else f'{category} flood stage'
            text=(f'{name}: {state} observed {when}.' if value.get('observed') else
                  f'NWS: {name} forecast at {state} {"as late as " if value.get("at_horizon") else ""}{when}.')
            alerts.append((priority[category],text))
        category=value.get('baseline_category')
        if category in STAGE_ALERTS and value.get('baseline_time'):
            state=f'{category} stage' if category in {'near action','action'} else f'{category} flood stage'
            alerts.append((priority[category],f'{name}: {state} observed {stamp(value["baseline_time"])}.'))
    return max(alerts,default=(0,None))[1]

def operational_headline(operational, changes=()):
    for gauge,value in operational.get('rivers',{}).items():
        if river_signal(value,gauge) and not value.get('observed'):
            if value.get('forecast_hazard'):
                return f'NWS: {RIVERS[gauge]} forecast reaches action or flood stage.'
            return (f'NWS: {RIVERS[gauge]} forecast rises to {value["cfs"]:,} cfs '
                    f'{"by" if value.get("at_horizon") else "around"} {stamp(value["time"])}.')
    for gauge,value in operational.get('rivers',{}).items():
        if (drop:=value.get('post_forecast_drop')) and any(
            change.startswith(f"{RIVERS[gauge]}: observed flow fell from ") for change in changes
        ):
            return f'{RIVERS[gauge]}: observed flow fell to {drop["to_cfs"]:,} cfs.'
    for value in operational.get('reservoirs',{}).values():
        if reservoir_signal(value):
            return f'USBR: {value["name"]} {value["percent_full"]}% full ({stamp(value["time"])}).'
    return None

def precip_headline(report,now):
    for day in ('Day 1','Day 2','Day 3','Days 4-5','Days 6-7','Days 1-7'):
        period=report['periods'].get(day)
        if period and period.get('average_in',0)>=.01 and wpc_time(period['valid_period'][-1])>now:
            return f'WPC maps precipitation in LPC for {short_range(period,include_time=True)}.'
    return 'No specific precipitation window confirmed in the available guidance.'

def river_notable(operational,changes,now):
    """Show a separate river text only for an actual rise, hazard, or change."""
    if river_change_lines(changes): return True
    return (any(river_signal(value,gauge) for gauge,value in operational.get('rivers',{}).items())
            or any(map(reservoir_signal,operational.get('reservoirs',{}).values())))

def hazard_lead(operational,now,report=None,changes=()):
    """Return the same (topic, headline) for the opening and both routing paths."""
    candidates=[]
    rivers=operational.get('rivers',{})
    river=official_river_headline(operational)
    if river:
        flooding=any({v.get('category'),v.get('baseline_category')} & {'minor','moderate','major'} for v in rivers.values())
        candidates.append((95 if flooding else 62,'rivers',river))
    other=operational_headline(operational,changes)
    if other: candidates.append((35,'rivers',other))
    outlook=active_outlook(operational,now)
    if outlook:
        n=outlook['level']
        candidates.append(({1:22,2:48,3:76,4:94}[n],'rivers',
                           f"WPC: {LEVELS[n]} excessive-rain risk in part of LPC: {stamp(outlook['start'])}–{stamp(outlook['end'])}."))
    for a in operational.get('nws',{}).get('alerts',[]):
        if dt(a['end'])<=now: continue
        event=a['event']; flood='flood' in event.lower()
        score=(100 if flood else 86) if 'Warning' in event else 60 if 'Watch' in event else 52
        when=('from '+stamp(a['start'])+' ' if dt(a['start'])>now else '')+'through '+stamp(a['end'])
        candidates.append((score,'rivers' if flood else 'snow',
                           f"NWS {event} for {a['where']} {when}. "+a['impact']))
    if report and report.get('snow',{}).get('active'):
        snow=official_snow_headline(report,now)
        if snow: candidates.append((40 if '70%+' in snow or '40–69%' in snow else 18,'snow',snow))
    _,topic,headline=max(candidates,key=lambda c:c[0],default=(0,None,None))
    return topic,headline.strip() if headline else None

def detail_order(mode,snow_follow,river_follow,operational,now,report=None):
    order=[name for include,name in ((snow_follow,'snow'),(river_follow,'rivers')) if include]
    if len(order)==2 and hazard_lead(operational,now,report)[0]=='rivers':
        order.reverse()
    return order

def product_line(snow_follow,river_follow,rrfs_ready,operational,now,mode,report=None):
    dry=mode=='dry'
    parts=[]
    if not dry and not rrfs_ready: parts.append('Current RRFS map/table unavailable.')
    return ' '.join(parts)

def distinct_discussion_context(lead,pattern):
    """Reject office-wide geography and duplicate alert boilerplate."""
    if not pattern: return False
    nonlocal_places=(r'\b(?:eastern )?Uintas?\b|\b(?:northwest|northwestern|northern) '
                     r'Colorado\b|\bI-70 corridor\b|\bGrand Mesa\b|\bVail Pass\b|'
                     r'\bRabbit Ears\b|\bCraig\b|\bRifle\b')
    if re.search(nonlocal_places,pattern,re.I): return False
    alert=r'\b(?:advisory|advisories|warning|warnings|watch|watches)\b'
    return not (lead and re.search(alert,lead,re.I) and re.search(alert,pattern,re.I))

def weather_brief(report,operational,reason,changes,now,mode=None,rrfs_ready=False,
                  snow_follow=None,river_follow=None,late=None,rrfs_skip=None,inline_river=None,
                  rrfs_silent_skip=False,rrfs_end=None):
    mode=mode or brief_mode(report,operational,reason,changes,now)
    periods=report['periods']
    period=periods['Days 1-7']
    day123=sum(periods[name]['average_in'] for name in ('Day 1','Day 2','Day 3'))
    first={'valid_period':[periods['Day 1']['valid_period'][0],periods['Day 3']['valid_period'][1]]}
    header=now.astimezone(ZoneInfo('America/Denver')).strftime(
        'LPC WEATHER | '+('MONITOR | ' if mode=='monitor' else '')+'%a %-m/%-d, %-I:%M %p %Z')
    qpf=(f"WPC county-average precipitation (liquid equivalent): "
         f"Days 1–3 ({short_range(first)}): {day123:.2f}\" | "
         f"Days 4–5 ({short_range(periods['Days 4-5'])}): {periods['Days 4-5']['average_in']:.2f}\" | "
         f"Days 6–7 ({short_range(periods['Days 6-7'])}): {periods['Days 6-7']['average_in']:.2f}\"")
    outlook=active_outlook(operational,now)
    risk=(f"{LEVELS[outlook['level']]} excessive-rain risk in part of LPC: "
          f"{stamp(outlook['start'])}–{stamp(outlook['end'])}" if outlook else None)
    changed_timing=timing_line(operational,now,changes,changed_only=True)
    timing=changed_timing or timing_line(operational,now,changes)
    risk_changes=[change for change in changes if change.startswith('WPC risk')]
    snow_follow=report.get('snow',{}).get('active',False) if snow_follow is None else snow_follow
    river_follow=river_notable(operational,changes,now) if river_follow is None else river_follow
    lines=[header]
    topic,lead=hazard_lead(operational,now,report,changes)
    pattern=(operational.get('nws',{}).get('discussion') or {}).get('text')
    warning_notes=[c.removeprefix('NWS warning: ') for c in changes if c.startswith('NWS warning: ')]
    used_warning=None
    for warning in warning_notes:
        base=warning.split(' (extended from ',1)[0].rstrip('.')+'.'
        if lead and lead.startswith(base):
            lead=warning+lead[len(base):]
            used_warning=warning
            break
    snow_odds_lead=bool(snow_follow and lead and re.match(r'^WPC: .*? chance of .*? snow in ',lead))
    if snow_odds_lead:
        lead=re.sub(r'^WPC: .*? chance of .*? snow in ', 'WPC: Accumulating snow possible in ',lead,count=1)
    risk_lines=[]
    for change in risk_changes:
        label,sep,window=change.removeprefix('WPC risk in part of LPC: ').partition(' | ')
        revised=re.fullmatch(r'(increased|decreased) (.+) to (.+)',label)
        if revised and sep:
            action='raised' if revised[1]=='increased' else 'lowered'
            line=f'WPC {action} excessive-rain risk from {revised[2]} to {revised[3]} in part of LPC ({window}).'
        elif sep and label.endswith(' (new monitored period)'):
            level=label.removesuffix(' (new monitored period)')
            line=f'WPC: {level} excessive-rain risk in part of LPC: {window}.'
        else:
            line=change
        if risk and sep and risk.endswith(': '+window) and lead=='WPC: '+risk+'.':
            lead=line
        else:
            risk_lines.append(line)
    if mode=='dry' and not lead and not changed_timing:
        end=short_range(period).split('–')[-1]
        lines.append(f'Summary: Essentially dry through {end}. WPC 7-day county-average precipitation: '
                     f'{period["average_in"]:.2f}" liquid equivalent.')
    else:
        summary=inline_river or lead or pattern or timing or precip_headline(report,now)
        if lead and distinct_discussion_context(lead,pattern) and len(lead)+len(pattern)<280:
            summary+=' '+pattern
        if late and not lead:
            summary='Little or no precipitation expected in the next few days.'
            if timing: summary+=' '+timing
        lines.append('Summary: '+summary)
        timing_shown=bool(timing and timing in summary)
        if timing and (not lead or changed_timing or snow_odds_lead) and not timing_shown and (mode!='dry' or changed_timing):
            lines.append(timing)
            timing_shown=True
        if mode!='dry' and not late: lines.append(qpf)
        if detail:=change_line(reason): lines.append(detail+'.')
        timing_changes=[change for change in changes if weather_change(change)
                        and not change.startswith(('WPC risk','NWS warning:'))]
        if timing_shown and changed_timing:
            timing_changes=[change for change in timing_changes if change.endswith('window removed')]
        if timing_changes: lines.append(timing_changes[0])
    for warning in warning_notes:
        if warning!=used_warning and warning not in (lead or ''):
            lines.append(warning)
    if risk_lines: lines.extend(risk_lines)
    elif not risk_changes and risk and lead!='WPC: '+risk+'.': lines.append(risk)
    closing=product_line(snow_follow,river_follow,rrfs_ready or bool(rrfs_skip) or rrfs_silent_skip,operational,now,mode,report)
    if report.get("snow",{}).get("unavailable"):
        lines.append("WPC snowfall probabilities unavailable.")
    if closing: lines.append(closing)
    if rrfs_skip: lines.append(rrfs_skip)
    elif rrfs_ready and not late:
        if coverage:=rrfs_coverage_note(report,rrfs_end): lines.append(coverage)
    return '\n'.join(lines)


def river_for_weather_lead(operational,changes,now,report,river_text):
    """Inline the full river detail when it covers the summary's lead event."""
    if not river_text:
        return None
    topic,lead=hazard_lead(operational,now,report,changes)
    detail=river_text.removeprefix('LPC RIVERS | ')
    # Don't replace a public warning or WPC risk headline with gauge data.
    names=tuple(RIVERS.values())+tuple(v['name'] for v in operational.get('reservoirs',{}).values())
    if topic!='rivers' or not lead or not any(
        lead.startswith((name+':', 'NWS: '+name+' ', 'USBR: '+name+' '))
        and detail.startswith(name+':') for name in names
    ):
        return None
    return detail


def no_significant_rises(operational, now):
    """Require complete, fresh guidance; significant = >=20% and >=100 cfs."""
    rivers=operational.get('rivers',{})
    for gauge in RIVERS.keys() - OBSERVED_ONLY_RIVERS:
        v=rivers.get(gauge)
        if not v or v.get('observed') or v.get('baseline_cfs') is None or v.get('post_forecast_drop'):
            return False
        if not -21600 <= (dt(v['baseline_time'])-now).total_seconds() <= 21600:
            return False
        if not 0 <= (now-dt(v['issued'])).total_seconds() <= 36*3600:
            return False
        if v['cfs']-v['baseline_cfs'] >= max(100,v['baseline_cfs']*.20):
            return False
    # A flat hydrograph at action/flood stage still needs explicit detail.
    return not any(v.get('category') in ('action','minor','moderate','major')
                   or v.get('baseline_category') in ('action','minor','moderate','major')
                   or v.get('forecast_hazard',False) for v in rivers.values())

def river_line(name,v,changes=()):
    """Write one line with one location, one current flow, and one valid time."""
    labels={'near action':'near action stage','action':'ACTION STAGE','minor':'MINOR FLOOD STAGE','moderate':'MODERATE FLOOD STAGE',
            'major':'MAJOR FLOOD STAGE','below action':'below action stage'}
    category=v['category']
    label=labels.get(category)
    flow=f'{v["cfs"]:,} cfs'
    stage=f'{v["stage_ft"]:.2f} ft' if v.get('stage_ft') is not None else ''
    clock=dt(v['time']).astimezone(ZoneInfo('America/Denver')).strftime('%a %-m/%-d, %-I:%M %p')
    timing=('max through ' if v.get('at_horizon') else 'around ')+clock
    readings=' / '.join(x for x in (stage,flow) if x)
    transition=next((re.fullmatch(r'([^→]+)→([^→]+)',c.removeprefix(name+': '))
                     for c in changes if c.startswith(name+': ') and '→' in c),None)
    delta=next((m for c in changes if (m:=re.fullmatch(
        re.escape(name)+r' forecast (increased|decreased) ([0-9,]+) to ([0-9,]+) cfs',c))
        and m[3]==f'{v["cfs"]:,}'),None)
    if v.get('observed'):
        if category in STAGE_ALERTS:
            return f'{name}: {label} observed {clock} ({readings}); no current NWS forecast'
        return f'{name}: {flow} observed {clock}'+(f' / {stage}' if stage else '')+(f' — {label}' if label else '')+'; no current NWS forecast'
    if category in STAGE_ALERTS:
        prior=(f' · previously {labels.get(transition[1],transition[1]).lower()}'
               if transition and transition[1] in STAGE_ALERTS else '')
        return f'{name}: NWS forecast'+(' now reaches ' if transition and category!='near action' else ': ')+f'{label} {timing} ({readings})'+prior
    suffix=f' — {label}' if label else ''
    if transition and transition[1] in STAGE_ALERTS:
        suffix+=f' · previously {labels[transition[1]].lower()}'
    if delta:
        return f'{name}: NWS forecast {delta[1]} {delta[2]} → {delta[3]} cfs ({timing})'+suffix
    return f'{name}: NWS forecast {flow}'+(f' / {stage}' if stage else '')+f' {timing}'+suffix

def reservoir_line(value):
    return (f"{value['name']}: {value['storage_af']:,} AF ({value['percent_full']}%); "
            f"{value['headroom_af']:,} AF headroom | in {value['inflow_cfs']:,} / out {value['release_cfs']:,} cfs")

RESERVOIR_GAUGES={
    'vallecito':{
        'inflows':(('lpac2','Los Pinos'),('vnbc2','Vallecito Creek')),
        'outflow':('lpvc2','LPVC2'),
    },
    'lemon':{
        'inflows':(('fric2','Florida River'),),
        'outflow':('frvc2','FRVC2'),
    },
}

def observed_flow(operational,gauge,now):
    """Return a fresh real-time observation carried by an NWPS gauge row."""
    value=operational.get('rivers',{}).get(gauge)
    if not value:
        return None
    if value.get('observed'):
        flow,time=value.get('cfs'),value.get('time')
    elif value.get('baseline_source')=='observed':
        flow,time=value.get('baseline_cfs'),value.get('baseline_time')
    else:
        return None
    if flow is None or not time or not 0 <= (now-dt(time)).total_seconds() <= 6*3600:
        return None
    return {'cfs':round(flow),'time':time}

def realtime_reservoir_line(key,value,operational,now):
    """Pair latest storage with observed tributary and downstream gauge flow."""
    setup=RESERVOIR_GAUGES.get(key)
    if not setup:
        return None
    inflows=[]
    for gauge,label in setup['inflows']:
        observation=observed_flow(operational,gauge,now)
        if not observation:
            return None
        inflows.append((label,observation))
    out_gauge,out_label=setup['outflow']
    outflow=observed_flow(operational,out_gauge,now)
    if not outflow:
        return None
    total=sum(observation['cfs'] for _,observation in inflows)
    breakdown=' + '.join(f"{label} {observation['cfs']:,}" for label,observation in inflows)
    observed_at=max([outflow['time'],*(observation['time'] for _,observation in inflows)],key=dt)
    observed_stamp=dt(observed_at).astimezone(ZoneInfo('America/Denver')).strftime('%a %-m/%-d %-I:%M %p')
    inflow_word='inflow' if len(inflows)==1 else 'inflows'
    return (f'{value["name"]}: USBR {value["percent_full"]}% full · observed {inflow_word} '
            f'{total:,} cfs ({breakdown}) · downstream flow {outflow["cfs"]:,} cfs at '
            f'{out_label} · observations through {observed_stamp}')

def river_brief(operational,changes,now,mode='routine'):
    lines=[]
    changes=river_change_lines(changes)
    matched=set()
    def urgency(item):
        v=operational.get('rivers',{}).get(item[0],{})
        levels={'major':4,'moderate':3,'minor':2,'action':1,'near action':0.5}
        return (-max(levels.get(v.get(k),0) for k in ('category','baseline_category')),
                dt(v['time']).timestamp() if v.get('time') else float('inf'))
    for gauge,name in sorted(RIVERS.items(),key=urgency):
        v=operational.get('rivers',{}).get(gauge)
        related=[c for c in changes if c.startswith((name+' ',name+':'))]
        if not v or not (related or river_signal(v,gauge)): continue
        if gauge not in DOWNSTREAM_DAM_GAUGES and (drop:=v.get('post_forecast_drop')) and not river_stage_signal(v):
            line=(f'{name}: observed flow fell from {drop["from_cfs"]:,} to '
                  f'{drop["to_cfs"]:,} cfs as of {stamp(drop["time"])}')
            if gauge not in {'lpvc2','frvc2'}:
                line+=f' · NWS forecast issued {stamp(v["issued"])} predates the drop'
            lines.append(line+'.')
            matched.update(related)
            continue
        info=river_line(name,v,related)
        if gauge in DOWNSTREAM_DAM_GAUGES:
            observed_changes=[c.removeprefix(name+': ') for c in related if c.startswith(name+': observed ')]
            if v.get('observed') and v.get('category')=='below action' and observed_changes:
                info=info.replace(' — below action stage',' — back below the near-action band')
            elif observed_changes:
                info+=' · '+' · '.join(observed_changes)
        if not v.get('observed') and not (gauge in DOWNSTREAM_DAM_GAUGES and observed_changes):
            if v.get('baseline_category') in STAGE_ALERTS:
                observed_label={'near action':'near action stage','action':'action stage','minor':'minor flood stage',
                                'moderate':'moderate flood stage','major':'major flood stage'}
                info+=f' · observed {observed_label[v["baseline_category"]]} as of {stamp(v["baseline_time"])}'
            elif not related and river_signal(v,gauge) and v.get('baseline_cfs') is not None:
                info+=f' · baseline {v["baseline_cfs"]:,} cfs'
        # Keep timing changes, but the line already communicates the current
        # stage or flow change. Don't repeat the gauge name or current peak.
        for change in related:
            prefix=name+' peak timing: '
            if change.startswith(prefix):
                previous=change.removeprefix(prefix).split('→',1)[0]
                info+=f' · peak previously {previous}'
        lines.append(info)
        matched.update(related)
    for key,value in operational.get('reservoirs',{}).items():
        related=[c for c in changes if c.startswith((value['name']+' storage ',value['name']+' release '))]
        if not (related or reservoir_signal(value)): continue
        if related:
            notes=[]
            for change in related:
                detail=change.removeprefix(value['name']+' ')
                if detail.startswith('release '):
                    notes.append('USBR daily-average '+detail.replace(' to ',' → ',1))
                else:
                    notes.append('USBR '+detail.replace(' to ',' → ',1))
            date=dt(value['time']).astimezone(ZoneInfo('America/Denver')).strftime('%a %-m/%-d')
            line=f"{value['name']}: {' · '.join(notes)} ({date})"
            setup=RESERVOIR_GAUGES.get(key)
            outflow=observed_flow(operational,setup['outflow'][0],now) if setup else None
            if outflow:
                line+=f' · downstream gauge {outflow["cfs"]:,} cfs observed {stamp(outflow["time"])}'
            lines.append(line)
            matched.update(related)
            continue
        info=realtime_reservoir_line(key,value,operational,now)
        if info:
            lines.append(info)
        else:
            # Never substitute USBR's computed inflow for unavailable gauges.
            info=(f'{value["name"]}: USBR {value["percent_full"]}% full · daily-average '
                  f'release {value["release_cfs"]:,} cfs · {stamp(value["time"])} · '
                  'real-time inflow/outflow gauges unavailable')
            lines.append(' · '.join([info,*related]))
        matched.update(related)
    lines.extend(c for c in changes if c not in matched)
    return '\n'.join(['LPC RIVERS | '+lines[0],*lines[1:]]) if lines else ''

DRY_TRANSITION = "Returned to dry pattern; routine alerts paused"
DRY_NOTICE = ("LPC WEATHER | Dry outlook. Morning and evening checks continue, "
              "but GroupMe stays quiet unless weather, rivers, or flood risk materially change.")

def rrfs_coverage_note(report, rrfs_end):
    """Explain when a posted short-range map misses the main WPC window."""
    if not rrfs_end:
        return None
    try:
        periods=report['periods']
        late=periods['Days 6-7']
        cutoff=wpc_time(rrfs_end)
        start,end=map(wpc_time,late['valid_period'])
        if not cutoff<=start<end:
            return None
        early=sum(float(periods[key]['average_in'])
                  for key in ('Day 1','Day 2','Day 3','Days 4-5'))
        average=float(late['average_in'])
        if average<0.10 or average<=early:
            return None
        local=cutoff.astimezone(ZoneInfo('America/Denver'))
        return (f"RRFS map/table cover only through {local:%a %-m/%-d at %-I:%M %p %Z}, "
                "before the main WPC precipitation window.")
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def late_precipitation_signal(report, rrfs_end):
    """Flag a meaningful WPC day 6–7 signal after a verified RRFS horizon."""
    if not rrfs_end or snow_summary(report.get('snow',{})):
        return None
    try:
        periods=report['periods']
        late=periods['Days 6-7']
        bounds=[datetime.fromisoformat(str(value).replace('Z','+00:00')) for value in late['valid_period']]
        start,end=(value.replace(tzinfo=timezone.utc) if value.tzinfo is None
                   else value.astimezone(timezone.utc) for value in bounds)
        if not (dt(rrfs_end)<=start<end):
            return None
        early=[periods[key] for key in ('Day 1','Day 2','Day 3','Days 4-5')]
        if sum(float(p['average_in']) for p in early)>=0.05 or any(float(p['max_in'])>=0.10 for p in early):
            return None
        average,maximum=(float(late[key]) for key in ('average_in','max_in'))
        if average<0.10 and maximum<0.25:
            return None
        return dict(start=start.isoformat(),end=end.isoformat(),average=average,maximum=maximum)
    except (KeyError, TypeError, ValueError):
        return None

def late_signal_changed(signal, baseline):
    if not baseline:
        return True
    # The WPC day 6–7 window rolls; do not re-alert just because it moved.
    return (abs(signal['average']-baseline['average'])>=0.10-1e-9
            or abs(signal['maximum']-baseline['maximum'])>=0.15-1e-9
            or signal['start']>=baseline['end'] or signal['end']<=baseline['start'])

def late_rrfs_skip_line(rrfs_end):
    return (f"No RRFS map or table: the verified model run ends {local_daypart(dt(rrfs_end))}, "
            "before the WPC outlook period.")


def late_signal_line(signal, rrfs_end):
    return (f"7-day heads-up: WPC shows {signal['average']:.2f} in countywide on average "
            f"and up to {signal['maximum']:.2f} in liquid equivalent "
            f"({short_range({'valid_period': [signal['start'], signal['end']]})}, WPC outlook period). "
            f"{late_rrfs_skip_line(rrfs_end)}")

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--force",action="store_true")
    parser.add_argument("--current",default="data/latest.json")
    parser.add_argument("--state",default="data/notification_state.json")
    parser.add_argument("--preview",action="store_true",help="Fetch and evaluate without sending or saving delivery state")
    parser.add_argument("--rrfs-ready",action="store_true",help="Current RRFS map/table rendered successfully")
    parser.add_argument("--rrfs-directory",type=Path,default=Path("data/rrfs-map"))
    parser.add_argument("--rrfs-state",type=Path,default=Path("data/rrfs_image_state.json"))
    args=parser.parse_args()
    report=json.loads(Path(args.current).read_text())
    state_path=Path(args.state)
    state=json.loads(state_path.read_text()) if state_path.exists() else {}
    now=datetime.now(ZoneInfo("America/Denver"))
    operational=collect(now)
    for error in operational["errors"]: print("Official source unavailable:",error)
    Path("data/operational_latest.json").write_text(json.dumps(operational,indent=2)+"\n")
    reason,new_state=decide(report,state,force=args.force,now=now)
    changes=compare(operational,state.get("operational",{}),now)
    if not 6<=now.hour<21:
        changes=[change for change in changes if change.startswith('NWS warning:')]
    new_river_signal=(river_notable(operational,[],now)
                      and not river_notable(state.get('operational',{}),[],now))
    if changes or (6<=now.hour<21 and new_river_signal):
        reason=reason or "River / flood / timing change"
        new_state["last_sent_at"]=now.isoformat()
    rrfs_end=os.getenv('RRFS_FORECAST_END')
    late=late_precipitation_signal(report,rrfs_end)
    late_alert=bool(late and 6<=now.hour<21 and
                    late_signal_changed(late,state.get('late_precipitation_alert')))
    if rrfs_end and not late:
        new_state.pop('late_precipitation_alert',None)
    texts=[]
    if new_state.get('status')=='wet':
        new_state.pop('dry_notice_sent', None)
    if reason:
        mode=brief_mode(report,operational,reason,changes,now)
        snow_follow=bool(report.get('snow',{}).get('active'))
        river_follow=river_notable(operational,changes,now)
        rrfs_ready=args.rrfs_ready and mode!='dry'
        rrfs_skip=late_rrfs_skip_line(rrfs_end) if late and not late_alert else None
        river_text=river_brief(operational,changes,now,mode) if river_follow else ''
        inline_river=river_for_weather_lead(operational,changes,now,report,river_text)
        texts=[weather_brief(report,operational,reason,changes,now,mode,rrfs_ready or bool(late_alert),
                            snow_follow,river_follow,late if late_alert else None,rrfs_skip,inline_river,
                            rrfs_silent_skip=os.getenv("RRFS_ZERO_TOTALS")=="true",rrfs_end=rrfs_end)]
        for product in detail_order(mode,snow_follow,bool(river_text and not inline_river),operational,now,report):
            texts.append(river_text if product=='rivers' else
                         snow_brief(report,reason,now,rrfs_ready,args.rrfs_directory,args.rrfs_state))
        new_state["operational"]=delivered_baseline(operational,state.get("operational",{}))
        if new_state.get('status')=='wet':
            new_state['wet_update_slot']=wet_slot(now)
            new_state['last_alert_totals']=totals(report)
    if (6<=now.hour<21 and new_state.get('status')=='dry'
            and not state.get('dry_notice_sent') and not operational.get('errors')
            and not any(change.startswith('NWS warning:') for change in changes)):
        if reason==DRY_TRANSITION:
            if changes or river_notable(operational,changes,now):
                texts[0]+="\n"+DRY_NOTICE.split(" | ",1)[1]
            else:
                texts=[DRY_NOTICE]
                # A dry-only notice does not establish a new river alert baseline.
                new_state['operational']=state.get('operational',{})
            new_state['dry_notice_sent']=True
        elif not reason and essentially_no_moisture(report):
            texts=[DRY_NOTICE]
            new_state['dry_notice_sent']=True
    if late_alert:
        line=late_signal_line(late,rrfs_end)
        if texts:
            texts[0]+="\n"+line
        else:
            texts=["LPC WEATHER | "+line]
        new_state['late_precipitation_alert']=late
    if args.preview:
        print('\n\n--- Separate GroupMe text ---\n\n'.join(texts) or "Quiet: no update required.")
        return
    if texts:
        bot=os.environ.get("GROUPME_BOT_ID")
        if not bot: raise RuntimeError("Missing GROUPME_BOT_ID Actions secret")
        # GroupMe bot messages have a 1,000-character limit. Preserve whole lines.
        for text in texts:
            for part in message_parts(text):
                response=audit_send("weather_text",part,lambda: requests.post(
                    "https://api.groupme.com/v3/bots/post",
                    json={"bot_id":bot,"text":part},timeout=30))
                response.raise_for_status()
                print("GroupMe HTTP",response.status_code,reason or ("7-day precipitation heads-up" if late_alert else "Initial dry notice"))
    else: print("Quiet: no update required.")
    if output:=os.getenv('GITHUB_OUTPUT'):
        with Path(output).open('a') as stream:
            stream.write(f'weather_sent={str(bool(texts)).lower()}\n')
    state_path.parent.mkdir(parents=True,exist_ok=True)
    state_path.write_text(json.dumps(new_state,indent=2)+"\n")

def message_parts(text,limit=950):
    parts=[]; current=""
    for line in text.splitlines():
        while len(line)>limit:
            if current: parts.append(current); current=""
            parts.append(line[:limit]); line=line[limit:]
        candidate=current+"\n"+line if current else line
        if len(candidate)>limit:
            parts.append(current); current=line
        else: current=candidate
    if current: parts.append(current)
    return parts
if __name__=="__main__": main()
