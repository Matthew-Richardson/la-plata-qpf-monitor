from copy import deepcopy
from datetime import datetime, timedelta, timezone
import pytest
from operational_monitor import compare, delivered_baseline, timing_window, river, reservoir
from groupme_notify import message_parts
import groupme_notify
import json
from tests.test_groupme import report

NOW=datetime(2026,10,19,18,tzinfo=timezone.utc)

def forecast(flow=1000):
    return {"rivers":{"drgc2":{"cfs":flow,"time":"2026-10-23T16:00:00Z",
        "category":"below action","at_horizon":False,"issued":NOW.isoformat()}},"timing":{},"outlooks":{}}

def test_cumulative_river_change_and_direction():
    old=forecast()
    assert not compare(forecast(1100),old,NOW)
    assert "increased 1,000 to 1,210" in compare(forecast(1210),old,NOW)[0]
    assert "decreased 1,000 to 750" in compare(forecast(750),old,NOW)[0]

def test_expired_peak_rolling_forward_is_not_a_river_alert():
    old=forecast(581); new=forecast(559)
    old['rivers']['drgc2']['time']=(NOW-timedelta(hours=11)).isoformat()
    new['rivers']['drgc2']['time']=(NOW+timedelta(hours=1)).isoformat()
    assert not compare(new,old,NOW)
    new['rivers']['drgc2']['category']='action'
    assert 'below action→action' in compare(new,old,NOW)[0]

def test_future_river_peak_timing_change_still_reported():
    old=forecast(581); new=forecast(559)
    new['rivers']['drgc2']['time']=(NOW+timedelta(hours=12)).isoformat()
    assert 'peak timing:' in compare(new,old,NOW)[0]

@pytest.mark.parametrize('change',[
    'Durango: NWS likely precipitation window removed',
    'Durango NWS timing: Fri 12/4 6 PM → Sat 12/5 1 AM',
    'WPC risk in part of LPC: Marginal',
])
def test_weather_only_change_cannot_create_river_text(change):
    assert not groupme_notify.river_notable(quiet_forecast(),[change],NOW)

def test_category_crossing_alerts_even_with_small_flow_change():
    old=forecast();new=forecast(1010)
    new['rivers']['drgc2']['category']='minor'
    assert 'below action→minor' in compare(new,old,NOW)[0]

def test_unavailable_does_not_clear_river_baseline():
    old=forecast();new={'rivers':{},'outlooks':{},'timing':{}}
    assert not compare(new,old,NOW)
    assert delivered_baseline(new,old)['rivers']==old['rivers']

def test_ero_rollover_does_not_alert_and_downgrade_does():
    v={'level':2,'start':'2026-10-21T12:00:00Z','end':'2026-10-22T12:00:00Z'}
    old={'outlooks':{v['end']:v}}
    assert not compare(deepcopy(old),old,NOW)
    new=deepcopy(old);new['outlooks'][v['end']]['level']=1
    assert 'decreased Slight to Marginal' in compare(new,old,NOW)[0]
    assert not compare({},old,NOW) # Missing outlook is not a downgrade.

def timing_data(start='2026-10-21T12:00:00Z',end='2026-10-23T12:00:00Z',open_end=False):
    return {'timing':{'Durango':{'window':{'start':start,'end':end,'open_end':open_end}}}}

def test_six_hour_timing_shift_and_horizon_guard():
    old=timing_data()
    assert not compare(timing_data(start='2026-10-21T15:00:00Z'),old,NOW)
    assert 'NWS timing' in compare(timing_data(start='2026-10-21T18:00:00Z'),old,NOW)[0]
    assert not compare(timing_data(end='2026-10-24T12:00:00Z',open_end=True),old,NOW)

def test_natural_event_progression_does_not_shift_onset():
    old=timing_data(start='2026-10-19T00:00:00Z')
    assert not compare(timing_data(start='2026-10-19T18:00:00Z'),old,NOW)

def test_hourly_probabilities_bridge_brief_gaps_but_ignore_isolated_showers():
    periods=[]
    for n in range(24):
        a=NOW+timedelta(hours=n)
        periods.append({'startTime':a.isoformat(),'endTime':(a+timedelta(hours=1)).isoformat(),
                        'probabilityOfPrecipitation':{'value':70 if n in [0,8,9,10,12,13,14] else 10}})
    w=timing_window(periods,NOW)
    assert w['start']==(NOW+timedelta(hours=8)).isoformat()
    assert w['end']==(NOW+timedelta(hours=15)).isoformat()

def test_nws_phase_only_when_hours_explicitly_identify_it():
    periods=[{'startTime':(NOW+timedelta(hours=n)).isoformat(),
              'endTime':(NOW+timedelta(hours=n+1)).isoformat(),
              'shortForecast':'Rain' if n<3 else 'Snow Showers',
              'probabilityOfPrecipitation':{'value':70}} for n in range(6)]
    assert timing_window(periods,NOW)['phase']=='rain or snow'
    periods[-1]['shortForecast']='Showers'
    assert 'phase' not in timing_window(periods,NOW)

def test_official_impact_and_timing_lead_before_change_detail():
    current=timing_data()
    current['timing']['Durango']['window']['phase']='rain'
    text=groupme_notify.weather_brief(report(),current,
         'Material change — forecast increased: County increased 0.30in',[],NOW)
    assert text.splitlines()[1].startswith('Summary: NWS: Rain likely Wednesday morning into Friday morning near Durango')
    assert 'Change: County increased 0.30"' in text
    assert text.count('Rain likely')==1

def test_disjoint_timing_windows_do_not_become_a_single_event():
    current=timing_data(end='2026-10-21T20:00:00Z')
    current['timing']['Ignacio']=timing_data(start='2026-10-22T20:00:00Z')['timing']['Durango']
    assert groupme_notify.timing_line(current,NOW)=='NWS: Precipitation likely Wednesday morning into Wednesday afternoon near Durango.'

def test_snow_headline_uses_official_terrain_and_validity_not_trend():
    r=report()
    r['periods']['Day 1']['valid_period']=['2026-10-19 18:00:00','2026-10-20 18:00:00']
    r['snow']={'active':True,'elevation_bands':{'Day 1':{'Above 9,000 ft':[
        {'threshold_in':4,'minimum_probability_pct':70},
        {'threshold_in':8,'minimum_probability_pct':70},
        {'threshold_in':12,'minimum_probability_pct':40}]}}}
    text=groupme_notify.weather_brief(r,{},'Snow guidance mixed',[],NOW)
    assert 'Summary: WPC: Accumulating snow possible in parts of the high country (Mon 10/19 12 PM–Tue 10/20 12 PM).' in text
    assert '70%' not in text and '8"+ snow' not in text
    assert 'mixed' not in text
    detail=groupme_notify.snow_brief(r,'Snow guidance mixed',NOW)
    assert 'Above 9,000 ft:' in detail and '70' in detail and '8+' in detail

def test_dry_river_stage_alert_leads_over_dry_label():
    r=report(.05)
    r['periods']['Days 1-7']['max_in']=.10
    current=forecast()
    current['rivers']['drgc2']['category']='minor'
    text=groupme_notify.weather_brief(r,current,'No material changes',[],NOW)
    assert text.splitlines()[1].startswith('Summary: NWS: Animas at Durango forecast at minor flood stage')

def test_monitor_follows_lead_hazard_without_adding_posts():
    current=forecast()
    current['rivers']['drgc2']['category']='minor'
    order=groupme_notify.detail_order
    assert order('monitor',True,True,current,NOW)==['rivers','snow']
    assert order('monitor',True,True,quiet_forecast(),NOW)==['snow','rivers']
    assert order('monitor',True,False,current,NOW)==['snow']
    assert order('storm tracking',True,True,current,NOW)==['rivers','snow']
    current['rivers']['drgc2']['category']='action'
    current['nws']={'alerts':[{'event':'Winter Storm Warning','start':NOW.isoformat(),
        'end':(NOW+timedelta(hours=8)).isoformat(),'where':'Southwest San Juan Mountains',
        'impact':'Travel could be difficult.'}]}
    assert order('monitor',True,True,current,NOW)==['snow','rivers']
    assert 'Winter Storm Warning' in groupme_notify.hazard_lead(current,NOW)[1]
    current['rivers']['drgc2']['category']='minor'
    assert groupme_notify.product_line(True,True,True,current,NOW,'monitor')==''

def test_nws_advisory_only_for_current_local_area(monkeypatch):
    from operational_monitor import local_alerts
    from shapely.geometry import box
    p={'status':'Actual','messageType':'Update','event':'Winter Weather Advisory',
       'effective':NOW.isoformat(),'sent':NOW.isoformat(),
       'expires':(NOW+timedelta(hours=12)).isoformat(),
       'geocode':{'UGC':['COZ019']},
       'description':'* WHERE...Southwest San Juan Mountains.\n\n* IMPACTS...Travel could be difficult.'}
    other=dict(p,geocode={'UGC':['COZ001']})
    expired=dict(p,expires=NOW.isoformat())
    monkeypatch.setattr('operational_monitor.get',lambda url:{'features':[
        {'properties':x} for x in (other,expired,p)]})
    alerts=local_alerts(box(-109,36,-107,38),NOW)
    assert len(alerts)==1 and alerts[0]['impact']=='Travel could be difficult.'

def test_only_local_fresh_discussion_text(monkeypatch):
    from operational_monitor import local_discussion
    issued=NOW.isoformat()
    doc={'issuingOffice':'GJT','issuanceTime':issued,'productText':
        '\n.DISCUSSION...\nRain will spread into Durango after the cold front arrives tonight.\n.AVIATION...\n'}
    monkeypatch.setattr('operational_monitor.get',lambda url:doc if url.endswith('/abc') else
                        {'@graph':[{'id':'abc','issuanceTime':issued}]})
    assert local_discussion(NOW)['text'].startswith('Rain will spread into Durango')
    assert local_discussion(NOW+timedelta(days=1)) is None

def test_office_wide_afd_sentence_does_not_enter_lpc_summary(monkeypatch):
    from operational_monitor import local_discussion
    issued=NOW.isoformat()
    doc={'issuingOffice':'GJT','issuanceTime':issued,'productText':
        '\n.KEY MESSAGES...\nWinter Weather advisories for 4 to 10 inches remain in effect '
        'for the eastern Uintas and southern San Juans through Sunday.\n'
        '\n.DISCUSSION...\nSnow in the southern San Juans will taper Saturday morning.\n'}
    monkeypatch.setattr('operational_monitor.get',lambda url:doc if url.endswith('/abc') else
                        {'@graph':[{'id':'abc','issuanceTime':issued}]})
    assert local_discussion(NOW)['text']=='Snow in the southern San Juans will taper Saturday morning.'

def test_alert_summary_does_not_repeat_or_import_nonlocal_afd_geography():
    current=quiet_forecast()
    current['nws']={
        'alerts':[{'event':'Winter Weather Advisory','start':NOW.isoformat(),
            'end':(NOW+timedelta(hours=12)).isoformat(),
            'where':'Southwest San Juan Mountains','impact':'Travel could be very difficult.'}],
        'discussion':{'text':'Winter Weather advisories for 4 to 10 inches remain in effect '
            'for the eastern Uintas and southern San Juans through Sunday.'}}
    text=groupme_notify.weather_brief(report(),current,'No material changes',[],NOW,
                                      'storm tracking',rrfs_ready=True)
    summary=text.splitlines()[1]
    assert summary.count('Winter Weather Advisory')==1
    assert 'eastern Uintas' not in text
    assert 'Travel could be very difficult.' in summary

def test_groupme_chunks_fit_and_preserve_lines():
    text='\n'.join('Forecast '+str(n)+' '+('x'*150) for n in range(20))
    chunks=message_parts(text)
    assert max(map(len,chunks))<=950
    assert '\n'.join(chunks)==text

def test_river_units_freshness_and_stage_category(monkeypatch):
    meta={'flood':{'categories':{'minor':{'stage':8}}}}
    series={'forecast':{'issuedTime':NOW.isoformat(),'secondaryUnits':'kcfs','primaryUnits':'ft','data':[
        {'validTime':(NOW+timedelta(days=1)).isoformat(),'secondary':1.5,'primary':8.1},
        {'validTime':(NOW+timedelta(days=2)).isoformat(),'secondary':1.,'primary':7.}]}}
    monkeypatch.setattr('operational_monitor.get',lambda u:series if u.endswith('stageflow') else meta)
    r=river('drgc2',NOW)
    assert r['cfs']==1500 and r['category']=='minor'
    series['forecast']['issuedTime']=(NOW-timedelta(days=2)).isoformat()
    with pytest.raises(ValueError,match='stale'):river('drgc2',NOW)

@pytest.mark.parametrize(('forecast_data','reason'),[
    ({},'no river forecast'),
    ({'issuedTime':'0001-01-01T00:00:00Z'},'no river forecast'),
    ({'issuedTime':(NOW-timedelta(hours=44)).isoformat()},'stale river forecast'),
    ({'issuedTime':NOW.isoformat(),'secondaryUnits':'cfs','data':[]},'no future river forecast'),
])
def test_fresh_observation_survives_unavailable_forecast(monkeypatch,forecast_data,reason):
    meta={'flood':{'categories':{'action':{'stage':4.0}}}}
    series={'forecast':forecast_data,'observed':{
        'secondaryUnits':'kcfs','primaryUnits':'ft','data':[
            {'validTime':(NOW-timedelta(minutes=45)).isoformat(),'secondary':.146,'primary':3.95}]}}
    monkeypatch.setattr('operational_monitor.get',lambda u:series if u.endswith('stageflow') else meta)
    result=river('lpac2',NOW)
    assert result['observed'] and result['cfs']==146
    assert result['forecast_unavailable']==reason
    assert result['category']=='below action'
    series['observed']['data'][0]['validTime']=(NOW-timedelta(hours=7)).isoformat()
    with pytest.raises(ValueError,match='stale river observation'):
        river('lpac2',NOW)

def test_observation_fallback_does_not_overwrite_delivered_forecast():
    old={'rivers':{'lpac2':{'cfs':1200,'observed':False}}}
    current={'rivers':{'lpac2':{'cfs':146,'observed':True,'forecast_unavailable':'stale river forecast'}}}
    assert delivered_baseline(current,old)['rivers']['lpac2']==old['rivers']['lpac2']

def test_unchanged_forecast_and_sustained_observed_drop_are_not_a_forecast_rise(monkeypatch):
    issued=NOW-timedelta(hours=10)
    meta={'flood':{'categories':{'action':{'stage':4.95}}}}
    series={
        'forecast':{'issuedTime':issued.isoformat(),'secondaryUnits':'kcfs','primaryUnits':'ft',
                    'data':[{'validTime':(NOW+timedelta(hours=1)).isoformat(),'secondary':.4,'primary':4.43}]},
        'observed':{'secondaryUnits':'kcfs','primaryUnits':'ft','data':[
            {'validTime':(NOW-timedelta(hours=age)).isoformat(),'secondary':flow,'primary':stage}
            for age,flow,stage in [(11,.377,4.88),(6,.377,4.88),(4,.036,3.55),(3,.036,3.55),
                                   (2,.036,3.55),(1,.036,3.55),(.5,.036,3.55)]]}}
    monkeypatch.setattr('operational_monitor.get',lambda u:series if u.endswith('stageflow') else meta)
    value=river('lpvc2',NOW)
    assert value['baseline_cfs']==36 and value['cfs']==400
    assert value['post_forecast_drop']['from_cfs']==377
    assert not groupme_notify.river_signal(value, 'lpvc2')
    current={'rivers':{'lpvc2':value}}
    previous={'rivers':{'lpvc2':{k:v for k,v in value.items() if k!='post_forecast_drop'}}}
    changes=compare(current,previous,NOW)
    assert not changes
    assert not groupme_notify.river_brief(current, changes, NOW)
    assert groupme_notify.operational_headline(current, changes) is None
    assert not compare(current,delivered_baseline(current,previous),NOW)
    assert groupme_notify.river_signal({**value,'forecast_hazard':True})
    assert groupme_notify.river_signal({**value,'baseline_category':'action'})

    series['forecast']['issuedTime']=(NOW-timedelta(hours=1)).isoformat()
    refreshed=river('lpvc2',NOW)
    assert 'post_forecast_drop' not in refreshed and not groupme_notify.river_signal(refreshed, 'lpvc2')

def test_lemon_uses_fresh_observation_when_no_forecast(monkeypatch):
    meta={'flood':{'categories':{'action':{'stage':3.9}}}}
    series={
        'forecast':{'issuedTime':'0001-01-01T00:00:00Z'},
        'observed':{'issuedTime':NOW.isoformat(),'secondaryUnits':'kcfs','primaryUnits':'ft','data':[
            {'validTime':(NOW-timedelta(minutes=15)).isoformat(),'secondary':1.02,'primary':3.81}]}}
    monkeypatch.setattr('operational_monitor.get',lambda u:series if u.endswith('stageflow') else meta)
    r=river('fric2',NOW)
    assert r['cfs']==1020 and r['observed'] and r['category']=='below action'

def test_river_brief_labels_lemon_as_observed():
    current=forecast()
    current['rivers']['fric2']={'cfs':1020,'time':NOW.isoformat(),'category':'action',
        'stage_ft':3.81,'issued':NOW.isoformat(),'at_horizon':False,'observed':True}
    text=groupme_notify.river_brief(current,[],NOW)
    assert 'Florida above Lemon: ACTION STAGE observed' in text
    assert '1,020 cfs' in text
    assert 'no current NWS forecast' in text

def test_failed_send_preserves_delivery_baseline(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path/'data').mkdir()
    (tmp_path/'data/latest.json').write_text(json.dumps(report()))
    baseline={'status':'wet','last_alert_totals':{'county':2.0}}
    state_path=tmp_path/'data/notification_state.json'
    state_path.write_text(json.dumps(baseline))
    operational={**forecast(),'errors':[]}
    monkeypatch.setattr(groupme_notify,'collect',lambda now:operational)
    monkeypatch.setattr(groupme_notify,'decide',lambda *a,**k:('Manual status',dict(baseline)))
    monkeypatch.setenv('GROUPME_BOT_ID','test-only')
    monkeypatch.setattr('sys.argv',['groupme_notify.py'])
    def fail(*a,**k):raise RuntimeError('simulated delivery failure')
    monkeypatch.setattr(groupme_notify.requests,'post',fail)
    with pytest.raises(RuntimeError,match='simulated'):groupme_notify.main()
    assert json.loads(state_path.read_text())==baseline

def test_preview_never_sends_or_saves_baseline(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path/'data').mkdir()
    (tmp_path/'data/latest.json').write_text(json.dumps(report()))
    monkeypatch.setattr(groupme_notify,'collect',lambda now:{**forecast(),'errors':[]})
    monkeypatch.setattr('sys.argv',['groupme_notify.py','--preview'])
    monkeypatch.setattr(groupme_notify.requests,'post',lambda *a,**k:pytest.fail('preview sent a message'))
    groupme_notify.main()
    assert not (tmp_path/'data/notification_state.json').exists()

def test_wet_brief_omits_non_notable_river_text(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path/'data').mkdir()
    (tmp_path/'data/latest.json').write_text(json.dumps(report()))
    monkeypatch.setattr(groupme_notify,'collect',lambda now:{**forecast(),'errors':[]})
    monkeypatch.setattr(groupme_notify,'decide',lambda *a,**k:('No material changes',{'status':'wet'}))
    monkeypatch.setattr(groupme_notify,'compare',lambda *a:[])
    monkeypatch.setattr('sys.argv',['groupme_notify.py'])
    monkeypatch.setenv('GROUPME_BOT_ID','test-only')
    posts=[]
    class Response:
        status_code=202
        def raise_for_status(self):pass
    def send(*a,**k):posts.append(k['json']['text']);return Response()
    monkeypatch.setattr(groupme_notify.requests,'post',send)
    groupme_notify.main()
    assert len(posts)==1
    assert posts[0].startswith('LPC WEATHER |')
    assert 'Animas at Durango' not in posts[0]
    assert 'Gauge basins' not in posts[0]
    assert 'Days 1–3' in posts[0] and 'Days 4–5' in posts[0] and 'Days 6–7' in posts[0]
    assert 'Summary:' in posts[0]
    assert 'WPC county-average precipitation (liquid equivalent):' in posts[0]
    assert 'Big picture:' not in posts[0]
    assert 'NBM' not in posts[0]
    assert 'River guidance incomplete.' not in posts[0]
    assert 'Current RRFS map/table unavailable.' in posts[0]
    assert all(len(t)<=1000 for t in posts)
    assert json.loads((tmp_path/'data/notification_state.json').read_text())['operational']['rivers']


@pytest.mark.parametrize("prior", [{}, {"status":"wet","dry_streak":1}])
def test_initial_dry_notice_posts_once_without_advancing_alert_baseline(tmp_path,monkeypatch,prior):
    monkeypatch.chdir(tmp_path)
    (tmp_path/'data').mkdir()
    dry=report(0.0)
    dry['periods']['Days 1-7']['max_in']=0.0
    (tmp_path/'data/latest.json').write_text(json.dumps(dry))
    baseline={'rivers':{'fric2':{'cfs':38}}}
    (tmp_path/'data/notification_state.json').write_text(json.dumps({**prior,'operational':baseline}))
    monkeypatch.setattr(groupme_notify,'collect',lambda now:{'errors':[]})
    monkeypatch.setattr(groupme_notify,'compare',lambda *a:[])
    monkeypatch.setattr('sys.argv',['groupme_notify.py'])
    monkeypatch.setenv('GROUPME_BOT_ID','test-only')
    class Clock(datetime):
        @classmethod
        def now(cls,tz):
            return datetime(2026,12,9,6,30,tzinfo=tz)
    monkeypatch.setattr(groupme_notify,'datetime',Clock)
    posts=[]
    class Response:
        status_code=202
        def raise_for_status(self):pass
    def send(*a,**k):
        posts.append(k['json']['text'])
        return Response()
    monkeypatch.setattr(groupme_notify.requests,'post',send)
    for _ in range(2):
        groupme_notify.main()
    assert posts==[groupme_notify.DRY_NOTICE]
    state=json.loads((tmp_path/'data/notification_state.json').read_text())
    assert state['operational']['rivers']==baseline['rivers']
    if not prior:
        assert 'last_sent_at' not in state
    assert state["dry_notice_sent"] is True


def test_quiet_rivers_are_explicitly_suppressed_in_weather_summary():
    current=quiet_forecast()
    text=groupme_notify.weather_brief(report(),current,'No material changes',[],NOW,
                                      'storm tracking',rrfs_ready=True)
    assert 'Next:' not in text
    assert 'No notable snow or river signal.' not in text
    assert 'LPC RIVERS |' not in text


def test_notable_river_signal_keeps_separate_river_product():
    current=quiet_forecast()
    current['rivers']['drgc2']['cfs']=1300
    assert groupme_notify.river_notable(current,[],NOW)
    text=groupme_notify.weather_brief(report(),current,'River / flood / timing change',[],NOW,
                                      'storm tracking',rrfs_ready=True)
    assert 'Next:' not in text
    river=groupme_notify.river_brief(current,[],NOW)
    assert river.startswith('LPC RIVERS | Animas at Durango: NWS forecast')
    assert '1,300 cfs' in river and 'baseline 1,000 cfs' in river
    assert 'Vallecito' not in river and '\n' not in river


def test_observed_only_river_at_action_stage_is_not_suppressed():
    current=quiet_forecast()
    current['rivers']['fric2']={'cfs':500,'time':NOW.isoformat(),'category':'action',
        'issued':NOW.isoformat(),'at_horizon':False,'observed':True,'forecast_hazard':False}
    assert groupme_notify.river_notable(current,[],NOW)


def test_snow_probabilities_move_to_separate_lpc_snow_text():
    current=report()
    rows=lambda four,eight=0,twelve=0:[
        {'threshold_in':4,'minimum_probability_pct':four},
        {'threshold_in':8,'minimum_probability_pct':eight},
        {'threshold_in':12,'minimum_probability_pct':twelve}]
    current['snow']={'active':True,
        'periods':{'Day 1':[{'threshold_in':4,'minimum_probability_pct':70}],
                   'Day 2':[],'Day 3':[]},
        'point_probabilities':{
            'Durango':{'Day 1':rows(40,10),'Day 2':rows(0),'Day 3':rows(0)},
            'Purgatory':{'Day 1':rows(70,40,10),'Day 2':rows(0),'Day 3':rows(0)}},
        'elevation_bands':{'Day 1':{'Below 7,000 ft':rows(40,10),
                                   'Above 9,000 ft':rows(70,40,10)}}}
    weather=groupme_notify.weather_brief(current,quiet_forecast(),'Snow guidance increased',[],NOW,
                                         'storm tracking',rrfs_ready=True)
    snow=groupme_notify.snow_brief(current,'Snow guidance increased',NOW)
    assert 'Next:' not in weather
    assert 'WPC point odds' not in weather and '70–100%' not in weather
    assert snow.startswith('LPC SNOW |')
    assert 'Trend (WPC): Increased.' in snow
    assert 'Below 7,000 ft: 40–69% for 4+" in some areas' in snow
    assert 'Above 9,000 ft: 70%+ for 4+", 40–69% for 8+" in some areas' in snow
    assert 'Purgatory' not in snow and 'Durango' not in snow
    bands=current['snow']['elevation_bands']['Day 1']
    bands['7,000–9,000 ft']=bands['Above 9,000 ft']
    snow=groupme_notify.snow_brief(current,'Snow guidance increased',NOW)
    assert '7,000 ft and above:' in snow and snow.count('40–69% for 8+"')==1

def test_stage_labels_are_in_every_river_brief_even_if_unchanged():
    for category,label in [('action','ACTION STAGE'),('minor','MINOR FLOOD STAGE'),
                           ('moderate','MODERATE FLOOD STAGE'),('major','MAJOR FLOOD STAGE')]:
        current=forecast();current['rivers']['drgc2'].update(category=category,stage_ft=8.1)
        text=groupme_notify.river_brief(current,[],NOW)
        assert label in text and '8.10 ft' in text


def quiet_forecast():
    result=forecast(1050)
    row=result['rivers']['drgc2']
    row.update(baseline_cfs=1000,baseline_time=NOW.isoformat())
    result['rivers']={g:deepcopy(row) for g in ('drgc2','vnbc2','lpac2','lpvc2','lphc2','frvc2')}
    return result


def test_quiet_rivers_have_no_standalone_text():
    assert groupme_notify.river_brief(quiet_forecast(),[],NOW)==''


def test_event_mode_for_moderate_ero_and_reservoir_details():
    current=quiet_forecast()
    current['outlooks']={'x':{'level':3,'start':NOW.isoformat(),
        'end':(NOW+timedelta(days=1)).isoformat()}}
    current['reservoirs']={
        'vallecito':{'name':'Vallecito','storage_af':116000,'capacity_af':129700,
            'percent_full':89,'headroom_af':13700,'inflow_cfs':1200,'release_cfs':900,
            'time':'2026-10-19T07:00:00Z'},
        'lemon':{'name':'Lemon','storage_af':36000,'capacity_af':40146,
            'percent_full':90,'headroom_af':4146,'inflow_cfs':400,'release_cfs':200,
            'time':'2026-10-19T07:00:00Z'}}
    assert groupme_notify.brief_mode(report(),current,'No material changes',[],NOW)=='monitor'
    text=groupme_notify.river_brief(current,[],NOW,'monitor')
    assert text.startswith('LPC RIVERS | Lemon: USBR 90% full')
    assert '\n' not in text and 'Vallecito' not in text


def test_reservoir_text_uses_realtime_gauges_not_computed_usbr_inflow():
    current=quiet_forecast()
    observed=(NOW-timedelta(minutes=15)).isoformat()
    for gauge,flow in {'lpac2':141,'vnbc2':62,'lpvc2':1410,'frvc2':13}.items():
        current['rivers'][gauge].update(
            baseline_cfs=flow,baseline_time=observed,baseline_source='observed')
    current['rivers']['fric2']={
        'cfs':33,'time':observed,'category':'below action','issued':observed,
        'at_horizon':False,'observed':True,'forecast_hazard':False}
    current['reservoirs']={
        'vallecito':{'name':'Vallecito','storage_af':101183,'capacity_af':129700,
            'percent_full':78,'headroom_af':28517,'inflow_cfs':1047,'release_cfs':1160,
            'time':'2026-10-19T07:00:00Z'},
        'lemon':{'name':'Lemon','storage_af':32903,'capacity_af':40146,
            'percent_full':82,'headroom_af':7243,'inflow_cfs':59,'release_cfs':13,
            'time':'2026-10-19T07:00:00Z'}}
    text=groupme_notify.river_brief(
        current,['Vallecito release increased 523 to 1,160 cfs',
                 'Lemon release increased 5 to 13 cfs'],NOW)
    assert 'Vallecito: USBR daily-average release increased 523 → 1,160 cfs' in text
    assert 'downstream gauge 1,410 cfs observed Mon 10/19 11 AM' in text
    assert 'Lemon: USBR daily-average release increased 5 → 13 cfs' in text
    assert 'downstream gauge 13 cfs observed' in text
    assert '1,047' not in text and 'no flooding' not in text
    info=groupme_notify.realtime_reservoir_line('vallecito', current['reservoirs']['vallecito'], current, NOW)
    assert 'observed inflows 203 cfs (Los Pinos 141 + Vallecito Creek 62)' in info


def test_reservoir_text_never_falls_back_to_computed_inflow():
    current=quiet_forecast()
    current['reservoirs']={'vallecito':{
        'name':'Vallecito','storage_af':101183,'capacity_af':129700,
        'percent_full':78,'headroom_af':28517,'inflow_cfs':1047,'release_cfs':1160,
        'time':'2026-10-19T07:00:00Z'}}
    text=groupme_notify.river_brief(
        current,['Vallecito release increased 523 to 1,160 cfs'],NOW)
    assert 'daily-average release increased 523 → 1,160 cfs' in text
    assert 'downstream gauge' not in text
    assert '1,047' not in text


def test_dry_with_notable_rivers_announces_river_text_without_images():
    current=quiet_forecast()
    current['rivers']['drgc2'].update(category='action',stage_ft=8.1)
    dry=report(0.05)
    dry['periods']['Days 1-7']['max_in']=0.10
    text=groupme_notify.weather_brief(dry,current,'No material changes',[],NOW)
    assert 'Next:' not in text
    assert 'RRFS' not in text


def test_usbr_reservoir_table(monkeypatch):
    html='''<table><tbody><tr><td>18-Nov-2026</td><td>7657.73</td>
        <td>106206</td><td>517</td><td>684</td></tr></tbody></table>'''
    class Response:
        text=html
        def raise_for_status(self): pass
    monkeypatch.setattr('operational_monitor.requests.get',lambda *a,**k:Response())
    value=reservoir('vallecito',datetime(2026,11,19,18,tzinfo=timezone.utc))
    assert value['storage_af']==106206 and value['percent_full']==82
    assert value['headroom_af']==23494
    assert value['inflow_cfs']==517 and value['release_cfs']==684


@pytest.mark.parametrize('field,value',[
    ('cfs',1200),('category','action'),('baseline_category','minor'),
    ('forecast_hazard',True),('baseline_cfs',None),('observed',True),
    ('baseline_time',(NOW-timedelta(hours=7)).isoformat()),
    ('issued',(NOW-timedelta(hours=37)).isoformat())])
def test_quiet_summary_never_hides_rises_hazards_or_missing_data(field,value):
    current=quiet_forecast()
    current['rivers']['drgc2'][field]=value
    text=groupme_notify.river_brief(current,[],NOW)
    weather=groupme_notify.weather_brief(report(),current,'No material changes',[],NOW,
                                         'storm tracking',rrfs_ready=True)
    assert 'No significant river rises expected' not in weather
    if field in ('cfs','category','baseline_category','forecast_hazard'):
        assert 'Animas at Durango:' in text and 'Next:' not in weather
    else:
        assert not text and 'River guidance incomplete.' not in weather


def test_quiet_summary_requires_all_four_forecast_gauges():
    current=quiet_forecast()
    del current['rivers']['lpac2']
    assert 'No significant rises expected' not in groupme_notify.river_brief(current,[],NOW)


@pytest.mark.parametrize('observed_age,expected_source',[(1,'observed'),(7,'near-term forecast')])
def test_rise_baseline_uses_fresh_observations_then_near_forecast(monkeypatch,observed_age,expected_source):
    series={'forecast':{'issuedTime':NOW.isoformat(),'secondaryUnits':'kcfs','data':[
        {'validTime':(NOW+timedelta(hours=1)).isoformat(),'secondary':1.0},
        {'validTime':(NOW+timedelta(days=2)).isoformat(),'secondary':1.1}]},
        'observed':{'secondaryUnits':'cfs','data':[
            {'validTime':(NOW-timedelta(hours=observed_age)).isoformat(),'secondary':900}]}}
    monkeypatch.setattr('operational_monitor.get',lambda u:series if u.endswith('stageflow') else {})
    result=river('drgc2',NOW)
    assert result['baseline_source']==expected_source
    assert result['baseline_cfs']==(900 if observed_age==1 else 1000)


def test_no_rise_baseline_when_first_forecast_too_far_away(monkeypatch):
    series={'forecast':{'issuedTime':NOW.isoformat(),'secondaryUnits':'cfs','data':[
        {'validTime':(NOW+timedelta(days=1)).isoformat(),'secondary':1000}]}}
    monkeypatch.setattr('operational_monitor.get',lambda u:series if u.endswith('stageflow') else {})
    assert 'baseline_cfs' not in river('drgc2',NOW)


def test_new_warning_triggers_without_qpf_or_river_changes_and_reissue_is_quiet():
    warning = dict(event="Flood Warning", where="Animas River near Durango",
                   start=NOW.isoformat(), end=(NOW+timedelta(hours=4)).isoformat(),
                   tracking=["KGJT.FL.W.0012"], zones=["COC067"], severity="Severe",
                   source="original", impact="Flooding is possible.")
    current={"nws":{"alerts":[warning]}}
    changes=compare(current,{},NOW)
    assert len(changes)==1 and changes[0].startswith("NWS warning: NWS Flood Warning")
    assert not groupme_notify.river_notable(current,changes,NOW)
    text=groupme_notify.weather_brief(report(),current,"River / flood / timing change",
                                      changes,NOW,mode='dry')
    assert text.count("NWS Flood Warning")==1
    baseline=delivered_baseline(current,{})
    assert delivered_baseline({"nws":{}},baseline)["nws"]==baseline["nws"]
    reissued={"nws":{"alerts":[{**warning,"source":"fresh-id","impact":"Updated wording."}]}}
    assert compare(reissued,baseline,NOW)==[]
    extended={"nws":{"alerts":[{**warning,"end":(NOW+timedelta(hours=6)).isoformat()}]}}
    extension=compare(extended,baseline,NOW)
    assert len(extension)==1 and "extended from" in extension[0]
    text=groupme_notify.weather_brief(report(),extended,"River / flood / timing change",
                                      extension,NOW,mode='dry')
    assert text.count("NWS Flood Warning")==1 and "extended from" in text
    assert compare(current,baseline,NOW+timedelta(hours=5))==[]


def test_river_led_summary_contains_full_detail_once():
    current=quiet_forecast()
    current['rivers']['drgc2']['cfs']=1300
    change='Animas at Durango forecast increased 1,000 to 1,300 cfs'
    river=groupme_notify.river_brief(current,[change],NOW)
    inline=groupme_notify.river_for_weather_lead(current,[change],NOW,report(),river)
    assert inline and inline.startswith("Animas at Durango: NWS forecast")
    text=groupme_notify.weather_brief(report(),current,'River / flood / timing change',
                                     [change],NOW,rrfs_ready=True,inline_river=inline)
    assert 'Summary: '+inline in text and 'LPC RIVERS |' not in text
    assert 'forecast rises to' not in text
    current['nws']={'alerts':[dict(event='Flood Warning',where='Durango',
                            start=NOW.isoformat(),end=(NOW+timedelta(hours=1)).isoformat(),
                            impact='Avoid inundated roads.')]}
    assert groupme_notify.river_for_weather_lead(current,[change],NOW,report(),river) is None


def test_risk_upgrade_is_in_summary_once():
    end=(NOW+timedelta(hours=24)).isoformat()
    old={"outlooks":{end:dict(level=1,start=NOW.isoformat(),end=end)}}
    current={"outlooks":{end:{**old["outlooks"][end],"level":2}}}
    change=compare(current,old,NOW)
    text=groupme_notify.weather_brief(report(),current,"River / flood / timing change",
                                     change,NOW,mode='storm tracking',rrfs_ready=True)
    assert text.count("excessive-rain risk")==1
    assert "raised excessive-rain risk from Marginal to Slight" in text


def test_weather_omits_odds_when_snow_detail_follows():
    current=report()
    current["periods"]["Day 1"]["valid_period"]=[NOW.isoformat(),(NOW+timedelta(days=1)).isoformat()]
    current["snow"]={"active":True,"periods":{"Day 1":[{"threshold_in":4,"minimum_probability_pct":40}]}}
    text=groupme_notify.weather_brief(current,{},"Snow guidance increased",[],NOW,
                                     mode='storm tracking',rrfs_ready=True,snow_follow=True)
    assert 'Accumulating snow possible' in text and '40–69%' not in text
    assert '40–69%' in groupme_notify.snow_brief(current,"Snow guidance increased",NOW)


def test_pre_dawn_window_uses_one_morning_label():
    current=timing_data(start='2026-10-21T09:00:00Z',end='2026-10-21T17:00:00Z')
    assert 'before dawn through Wednesday morning' in groupme_notify.timing_line(current,NOW)


@pytest.mark.parametrize("gauge", ("drgc2", "lpvc2", "frvc2", "lphc2", "lpac2"))
@pytest.mark.parametrize("scenario", (
    "steady", "forecast rise", "forecast drop", "new flood", "observed flood",
    "new observed drop", "previous observed drop", "stale", "missing", "peak shift",
))
def test_river_text_reports_changed_flow_stage_and_timing_once(gauge, scenario):
    from operational_monitor import RIVERS

    def at(hours):
        return (NOW + timedelta(hours=hours)).isoformat()

    name = RIVERS[gauge]
    prior = dict(cfs=405, time=at(3), category="below action", stage_ft=3.8,
                 issued=at(-10), at_horizon=False, observed=False, forecast_hazard=False,
                 baseline_cfs=405, baseline_time=at(-1), baseline_category="below action")
    row = dict(prior)
    if scenario == "forecast rise":
        row["cfs"] = 530
    if scenario == "forecast drop":
        row["cfs"] = 280
    if scenario in ("new flood", "observed flood"):
        row.update(cfs=1200, category="minor", stage_ft=6.2)
        if scenario == "observed flood":
            row.update(observed=True, time=at(-1))
    if scenario in ("new observed drop", "previous observed drop"):
        row.update(baseline_cfs=236, post_forecast_drop=dict(
            from_cfs=405, to_cfs=236, start=at(-20), time=at(-1)))
        if scenario == "previous observed drop":
            prior["post_forecast_drop"] = row["post_forecast_drop"]
    if scenario == "stale":
        row["issued"] = at(-40)
    if scenario == "peak shift":
        prior["cfs"] = row["cfs"] = 650
        prior["baseline_cfs"] = row["baseline_cfs"] = 630
        row["time"] = at(12)

    current = {"rivers": {} if scenario == "missing" else {gauge: row}}
    changes = compare(current, {"rivers": {gauge: prior}}, NOW)
    text = groupme_notify.river_brief(current, changes, NOW)
    quiet_dam = gauge in {"lpvc2", "frvc2"} and scenario in (
        "forecast rise", "forecast drop", "new observed drop", "peak shift")
    if quiet_dam or scenario in ("steady", "previous observed drop", "stale", "missing"):
        assert not text
        return
    assert text.count(name) == 1
    if scenario in ("forecast rise", "forecast drop"):
        assert f"405 → {row['cfs']} cfs" in text and "NWS forecast" in text
        assert text.count(f"{row['cfs']} cfs") == 1
    if scenario in ("new flood", "observed flood"):
        assert text.count("MINOR FLOOD STAGE") == 1 and "1,200 cfs" in text
    if scenario == "observed flood":
        assert "observed" in text and "no current NWS forecast" in text
    if scenario == "new observed drop":
        assert "observed flow fell" in text
        assert ("predates the drop" in text) == (gauge not in {"lpvc2", "frvc2"})
    if scenario == "peak shift":
        assert "peak previously" in text


@pytest.mark.parametrize("reservoir_key,name", [("vallecito", "Vallecito"), ("lemon", "Lemon")])
def test_reservoir_alerts_at_90_and_ignores_routine_operations(reservoir_key, name):
    prior = dict(name=name, percent_full=75, inflow_cfs=150, release_cfs=323,
                 time=NOW.isoformat())
    current = {**prior, "release_cfs": 212}
    def snapshot(row):
        return {"reservoirs": {reservoir_key: row}}
    assert not groupme_notify.reservoir_signal(current)
    assert not compare(snapshot(current), snapshot(prior), NOW)
    full = {**current, "percent_full": 90}
    assert groupme_notify.reservoir_signal(full)
    assert compare(snapshot(full), snapshot(current), NOW) == [f"{name} storage reached 90%"]
    assert not compare(snapshot(full), snapshot(full), NOW)
    assert not compare(snapshot(current), snapshot(full), NOW)


@pytest.mark.parametrize("gauge", ["lpvc2", "frvc2"])
@pytest.mark.parametrize("observed", [False, True])
def test_downstream_stage_transitions_only(gauge, observed):
    from operational_monitor import stage_category
    meta = {"flood": {"categories": {"action": {"stage": 7.0}, "minor": {"stage": 8.0}}}}
    assert stage_category(meta, 6.49, near_action=True) == "below action"
    assert stage_category(meta, 6.5, near_action=True) == "near action"
    assert stage_category(meta, 6.5) == "below action"
    assert stage_category({}, 6.5, near_action=True) == "undefined"
    def at(stage):
        return {"rivers": {gauge: dict(observed=observed, time=NOW.isoformat(),
                stage_ft=stage, category=stage_category(meta, stage, near_action=True))}}
    for before, after in [(6.49, 6.5), (6.5, 7.0), (7.0, 8.0), (8.0, 7.0), (6.5, 6.49)]:
        assert len(compare(at(after), at(before), NOW)) == 1
    for before, after in [(6.5, 6.9), (6.49, 6.0), (8.0, None)]:
        assert not compare(at(after), at(before), NOW)
