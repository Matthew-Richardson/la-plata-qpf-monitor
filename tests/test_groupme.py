from datetime import datetime
from zoneinfo import ZoneInfo
import pytest
from groupme_notify import (decide, message, essentially_no_moisture, brief_mode,
                            weather_brief, terrain_snow_lines, official_snow_headline)

def report(q=2.0):
    return {"area_schema":"gauge-catchments-v1",
            "periods": {**{name:{"average_in":0.1,"valid_period":["2026-10-08 12:00:00","2026-10-09 12:00:00"]} for name in ("Day 1","Day 2","Day 3","Days 4-5","Days 6-7")},
                        "Days 1-7":{"average_in":q,"min_in":0.1,"max_in":3.0,"valid_period":["2026-10-08 12:00:00","2026-10-15 12:00:00"]}},
            "gauge_catchments":{site:{"periods":{"Days 1-7":{"average_in":q}}}
            for site in ("09352900","09352800","09362750","09361500","09365500")}}
MORNING=datetime(2026,10,8,7,tzinfo=ZoneInfo("America/Denver"))
EVENING=datetime(2026,10,8,19,tzinfo=ZoneInfo("America/Denver"))

def test_wet_opening():
    reason,s=decide(report(),{},now=MORNING)
    assert "Wet pattern" in reason and s["status"]=="wet"

def test_unchanged_wet_morning_is_silent():
    _,state=decide(report(),{},now=EVENING)
    reason,state=decide(report(),state,now=MORNING)
    assert reason is None
    assert decide(report(),state,now=MORNING)[0] is None

def test_unchanged_wet_evening_is_silent():
    _,state=decide(report(),{},now=MORNING)
    assert decide(report(),state,now=MORNING.replace(hour=10))[0] is None
    reason,state=decide(report(),state,now=EVENING)
    assert reason is None
    assert decide(report(),state,now=EVENING.replace(hour=20))[0] is None

def test_material_change_increase_says_direction():
    _,state=decide(report(),{},now=EVENING)
    reason,_=decide(report(2.3),state,now=EVENING)
    assert reason.startswith("Material change — forecast increased:")
    assert "County increased 0.30in" in reason

def test_material_change_decrease_says_direction():
    _,state=decide(report(),{},now=EVENING)
    reason,_=decide(report(1.7),state,now=EVENING)
    assert reason.startswith("Material change — forecast decreased:")
    assert "County decreased 0.30in" in reason

def test_material_change_mixed_says_each_direction():
    _,state=decide(report(),{},now=EVENING)
    changed=report(2.3)
    changed["gauge_catchments"]["09352900"]["periods"]["Days 1-7"]["average_in"]=1.7
    reason,_=decide(changed,state,now=EVENING)
    assert reason.startswith("Material change — forecast mixed:")
    assert "County increased 0.30in" in reason
    assert "Vallecito decreased 0.30in" in reason

def test_dry_transition_once():
    _,state=decide(report(),{},now=EVENING)
    first,state=decide(report(0.1),state,now=EVENING)
    assert first is None
    reason,state=decide(report(0.1),state,now=EVENING)
    assert "dry pattern" in reason
    assert decide(report(0.1),state,now=EVENING)[0] is None

def test_force_dry():
    assert "Manual status" in decide(report(0.1),{},force=True,now=EVENING)[0]

def test_message():
    text=message(report(),"No material changes")
    assert "County 7-day avg" in text
    assert 'La Plata 2.00"' in text
    assert "flood guidance" not in text

def test_legacy_nbm_comparison_is_ignored():
    current=report()
    current["nbm"]={"status":"complete","totals":{
        "county":{"average_in":1.95},
        "09352900":{"average_in":2.30},
        "09352800":{"average_in":2.38},
        "09362750":{"average_in":2.35},
        "09361500":{"average_in":2.31},
        "09365500":{"average_in":1.76}}}
    assert message(current,"No material changes")==message(report(),"No material changes")
    assert "NBM" not in message(current,"No material changes")

def test_missing_nbm_does_not_change_weather_message():
    current=report()
    current["nbm"]={"status":"unavailable","error":"test"}
    assert "NBM comparison" not in message(current,"No material changes")

def test_material_change_message_is_quick_read_and_directional():
    text=message(report(),"Material change — forecast increased: County increased 0.30in, Los Pinos increased 0.25in")
    assert text.startswith("LPC precipitation | Rain increased")
    assert 'Change: County increased 0.30", Los Pinos increased 0.25"' in text
    assert "Valid:" not in text and "Basins:" not in text

def test_gauge_schema_migration_does_not_report_false_basin_change():
    old={"status":"wet","wet_update_slot":"2026-10-08 PM","qpf_area_schema":"huc10-v1",
         "last_alert_totals":{"county":2.0,"Vallecito":4.0,"La Plata":1.0}}
    reason,state=decide(report(),old,now=EVENING)
    assert reason is None
    assert state["qpf_area_schema"]=="gauge-catchments-v1"
    assert state["last_alert_totals"]["Vallecito"]==2.0

def test_snow_message_collapses_nested_probability_categories():
    current=report()
    current["snow"]={"active":True,"periods":{
        "Day 1":[
            {"threshold_in":4,"minimum_probability_pct":10},
            {"threshold_in":4,"minimum_probability_pct":40},
            {"threshold_in":8,"minimum_probability_pct":10}],
        "Day 2":[
            {"threshold_in":4,"minimum_probability_pct":10},
            {"threshold_in":4,"minimum_probability_pct":40},
            {"threshold_in":4,"minimum_probability_pct":70},
            {"threshold_in":8,"minimum_probability_pct":10},
            {"threshold_in":8,"minimum_probability_pct":40}],
        "Day 3":[]}}
    text=message(current,"Snow guidance increased")
    assert '40–69% for 4+"; 10–39% for 8+"' in text
    assert '70%+ for 4+"; 40–69% for 8+"' in text
    assert text.count('for 4+"')==2
    assert text.startswith("LPC precipitation | Snow increased")

def test_elevation_snow_message():
    current=report()
    current["snow"]={"active":True,"periods":{"Day 1":[{"threshold_in":4,"minimum_probability_pct":70}],"Day 2":[],"Day 3":[]},
        "elevation_bands":{"Day 1":{
            "Below 7,000 ft":[],
            "7,000–9,000 ft":[{"threshold_in":4,"minimum_probability_pct":40}],
            "Above 9,000 ft":[{"threshold_in":4,"minimum_probability_pct":70},{"threshold_in":8,"minimum_probability_pct":40}]}}}
    text=message(current,"Snow guidance increased")
    assert 'Below 7,000 ft: no mapped 10%+ chance of 4"+' in text
    assert '7,000–9,000 ft: 40–69% for 4+"' in text
    assert 'Above 9,000 ft: 70%+ for 4+"; 40–69% for 8+"' in text

def test_point_snow_message_replaces_elevation_list():
    current=report()
    rows=lambda a,b=0,c=0:[
        {"threshold_in":4,"minimum_probability_pct":a},
        {"threshold_in":8,"minimum_probability_pct":b},
        {"threshold_in":12,"minimum_probability_pct":c}]
    current["snow"]={"active":True,
        "periods":{"Day 1":[{"threshold_in":4,"minimum_probability_pct":70}],"Day 2":[],"Day 3":[]},
        "point_probabilities":{
            "Durango":{"Day 1":rows(40,10),"Day 2":rows(0),"Day 3":rows(0)},
            "Bayfield":{"Day 1":rows(0),"Day 2":rows(10),"Day 3":rows(0)},
            "Vallecito":{"Day 1":rows(70,40,10),"Day 2":rows(70),"Day 3":rows(0)}},
        "elevation_bands":{"Day 1":{"Below 7,000 ft":[{"threshold_in":4,"minimum_probability_pct":70}]}}}
    text=message(current,"Snow guidance increased")
    assert 'Snow | WPC point odds (24h, 5 AM–5 AM)' in text
    assert '≥4" H Vallecito, M Durango' in text
    assert '≥8" M Vallecito, S Durango' in text
    assert '≥12" S Vallecito' in text
    assert 'Below 7,000 ft' not in text

def test_legacy_nested_snow_state_does_not_create_false_change():
    current=report()
    current["snow"]={"active":True,"periods":{"Day 1":[
        {"threshold_in":4,"minimum_probability_pct":10},
        {"threshold_in":4,"minimum_probability_pct":40}],"Day 2":[],"Day 3":[]}}
    _,state=decide(current,{},now=EVENING)
    state["snow_signature"]=[["Day 1",4,10],["Day 1",4,40]]
    assert decide(current,state,now=EVENING)[0] is None

def test_first_elevation_state_does_not_create_false_change():
    current=report()
    current["snow"]={"active":True,"periods":{"Day 1":[{"threshold_in":4,"minimum_probability_pct":40}],"Day 2":[],"Day 3":[]},
        "elevation_bands":{"Day 1":{"Above 9,000 ft":[{"threshold_in":4,"minimum_probability_pct":40}]}}}
    _,state=decide(current,{},now=EVENING)
    state.pop("snow_elevation_signature")
    assert decide(current,state,now=EVENING)[0] is None

def test_point_summary_ignores_elevation_only_change():
    current=report()
    current["snow"]={"active":True,
        "periods":{"Day 1":[{"threshold_in":4,"minimum_probability_pct":40}],"Day 2":[],"Day 3":[]},
        "point_probabilities":{"Durango":{"Day 1":[{"threshold_in":4,"minimum_probability_pct":40}],
            "Day 2":[],"Day 3":[]}},
        "elevation_bands":{"Day 1":{"Above 9,000 ft":[{"threshold_in":4,"minimum_probability_pct":40}]}}}
    _,state=decide(current,{},now=EVENING)
    changed={**current,"snow":{**current["snow"],"elevation_bands":{"Day 1":{
        "Above 9,000 ft":[{"threshold_in":4,"minimum_probability_pct":70}]}}}}
    assert decide(changed,state,now=EVENING)[0] is None

@pytest.mark.parametrize("month", [1, 10])
@pytest.mark.parametrize("hour", [0, 1, 5, 21, 23])
@pytest.mark.parametrize("force", [False, True])
def test_quiet_hours_preserve_delivery_state(month, hour, force):
    _,state=decide(report(),{},now=MORNING)
    original=dict(state)
    now=datetime(2026,month,9,hour,tzinfo=ZoneInfo("America/Denver"))
    reason,next_state=decide(report(3.0),state,force=force,now=now)
    assert reason is None
    assert next_state==original
    assert state==original

def test_overnight_change_is_still_detected_next_morning():
    _,state=decide(report(),{},now=EVENING)
    night=datetime(2026,10,9,1,tzinfo=ZoneInfo("America/Denver"))
    reason,state=decide(report(3.0),state,now=night)
    assert reason is None
    morning=night.replace(hour=7)
    assert "Material change" in decide(report(3.0),state,now=morning)[0]

def test_overnight_wet_opening_is_deferred():
    night=datetime(2026,10,9,1,tzinfo=ZoneInfo("America/Denver"))
    reason,state=decide(report(),{},now=night)
    assert reason is None and state=={}
    assert decide(report(),state,now=night.replace(hour=7))[0]=="Wet pattern detected"

def test_overnight_dry_transition_is_not_marked_delivered():
    _,state=decide(report(),{},now=EVENING)
    _,state=decide(report(0.1),state,now=EVENING)
    night=datetime(2026,10,9,1,tzinfo=ZoneInfo("America/Denver"))
    reason,deferred=decide(report(0.1),state,now=night)
    assert reason is None and deferred==state
    assert "Returned to dry pattern" in decide(report(0.1),deferred,now=night.replace(hour=7))[0]

def test_quiet_hours_use_mountain_time_for_utc_input():
    night=datetime(2026,10,9,7,tzinfo=ZoneInfo("UTC"))
    assert decide(report(),{},now=night)[0] is None
    assert decide(report(),{},now=night.replace(hour=13))[0]=="Wet pattern detected"

@pytest.mark.parametrize("hour", [6,20])
def test_delivery_window_boundaries(hour):
    now=MORNING.replace(hour=hour)
    assert decide(report(),{},now=now)[0]=="Wet pattern detected"




def test_three_notification_modes():
    dry=report(0.05)
    dry["periods"]["Days 1-7"]["max_in"]=0.10
    assert essentially_no_moisture(dry)
    assert brief_mode(dry,{"outlooks":{},"rivers":{},"reservoirs":{}},
                      "Manual status: Dry pattern; monitoring continues",[],MORNING)=="dry"

    tracking=report(0.50)
    assert brief_mode(tracking,{"outlooks":{},"rivers":{},"reservoirs":{}},
                      "No material changes",[],MORNING)=="storm tracking"

    assert brief_mode(tracking,{"outlooks":{},"rivers":{},"reservoirs":{}},
                      "Material change — forecast increased: County increased 0.25in",
                      [],MORNING)=="monitor"


def test_dry_mode_is_one_compact_weather_text():
    dry=report(0.05)
    dry["periods"]["Days 1-7"]["max_in"]=0.10
    text=weather_brief(dry,{"outlooks":{},"timing":{}},
                       "Manual status: Dry pattern; monitoring continues",[],MORNING)
    assert text.count("\n")==1
    assert "Summary: Essentially dry" in text
    assert "Days 1–3" not in text and "Gauge basins" not in text


def test_localized_or_snow_moisture_prevents_dry_mode():
    localized=report(0.05)
    localized["periods"]["Days 1-7"]["max_in"]=0.25
    assert not essentially_no_moisture(localized)
    snow=report(0.05)
    snow["periods"]["Days 1-7"]["max_in"]=0.10
    snow["snow"]={"periods":{"Day 1":[{"threshold_in":4,"minimum_probability_pct":10}]}}
    assert not essentially_no_moisture(snow)

def test_late_wpc_signal_after_verified_rrfs_horizon():
    from groupme_notify import late_precipitation_signal, late_signal_changed, late_signal_line
    current=report(.114)
    current['periods']['Days 6-7'].update(average_in=.114,max_in=.25,
        valid_period=['2026-12-21 00:00:00','2026-12-23 00:00:00'])
    for period in ('Day 1','Day 2','Day 3','Days 4-5'):
        current['periods'][period].update(average_in=0,max_in=0)
    horizon='2026-12-19T06:00:00+00:00'
    signal=late_precipitation_signal(current,horizon)
    assert signal['average']==.114 and signal['maximum']==.25
    assert '0.11 in countywide' in late_signal_line(signal,horizon)
    assert late_signal_changed(signal,None)
    assert not late_signal_changed({**signal,'average':.13},signal)
    assert late_signal_changed({**signal,'maximum':.40},signal)
    assert late_precipitation_signal(current,None) is None
    assert late_precipitation_signal(current,'2026-12-21T12:00:00+00:00') is None
    current['periods']['Day 2']['max_in']=.10
    assert late_precipitation_signal(current,horizon) is None
    current['periods']['Day 2']['max_in']=0
    current['periods']['Days 6-7'].update(average_in=.05,max_in=.10)
    assert late_precipitation_signal(current,horizon) is None


def test_terrain_snow_odds_are_labeled_as_local_not_townwide():
    current=report()
    valley={"threshold_in":8,"minimum_probability_pct":70}
    high={"threshold_in":12,"minimum_probability_pct":70}
    current["snow"]={
        "elevation_bands":{"Day 1":{
            "Below 7,000 ft":[valley],
            "7,000–9,000 ft":[high],
            "Above 9,000 ft":[high],
        }},
        "point_probabilities":{"Ignacio":{"Day 1":[
            {"threshold_in":8,"minimum_probability_pct":10}
        ]}},
    }
    line,=terrain_snow_lines(current)
    assert 'Below 7,000 ft: 70%+ for 8+" in some areas' in line
    assert '7,000 ft and above: 70%+ for 12+" in some areas' in line
    assert 'Ignacio' not in line
    assert 'in parts of the high country' in official_snow_headline(current,MORNING)
