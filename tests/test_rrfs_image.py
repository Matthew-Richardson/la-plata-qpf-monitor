from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
from types import SimpleNamespace
from PIL import Image
import pytest
import rrfs_image as rrfs

NOW = datetime(2026,11,13,14,tzinfo=timezone.utc)

@pytest.fixture
def prepared(tmp_path):
    reference=json.loads((rrfs.ROOT/'assets/rrfs/watershed-weights.json').read_text())['grid']
    start=NOW.replace(hour=6)
    manifest={'initialized':start.isoformat(),'directory':'2026111306','completeThroughHour':84,
              'frames':[{'hour':84,'valid':(start+timedelta(hours=84)).isoformat()}],'grid':reference}
    grid={field:[.5]*(reference['width']*reference['height']) for field in ('qpf','rain','snow')}
    (tmp_path/'manifest.json').write_text(json.dumps(manifest))
    (tmp_path/'grid.json').write_text(json.dumps(grid))
    Image.new('RGB',(10,10)).save(tmp_path/rrfs.IMAGE)
    Image.new('RGB',(10,10)).save(tmp_path/rrfs.TABLE_IMAGE)
    (tmp_path/'current-profile.json').write_text(json.dumps({'cycle':manifest['directory']}))
    return tmp_path,manifest,grid


def test_forecast_freshness_completeness_and_grid_guards(prepared):
    _,m,g=prepared
    rrfs.validate_manifest(m,NOW)
    rrfs.validate_grid(g,m)
    with pytest.raises(ValueError,match='stale'):rrfs.validate_manifest(m,NOW+timedelta(days=1))
    m['completeThroughHour']=81
    with pytest.raises(ValueError,match='84-hour'):rrfs.validate_manifest(m,NOW)
    m['completeThroughHour']=84;m['grid']['width']+=1
    with pytest.raises(ValueError,match='grid changed'):rrfs.validate_manifest(m,NOW)


@pytest.mark.parametrize('value',[None,-1,float('nan'),float('inf')])
def test_invalid_grid_withheld(prepared,value):
    _,m,g=prepared;g['snow'][0]=value
    with pytest.raises(ValueError,match='invalid'):rrfs.validate_grid(g,m)


def test_requested_snow_points_are_configured():
    points=json.loads((rrfs.ROOT/'assets/rrfs/snow-points.json').read_text())['points']
    assert [point['name'] for point in points] == [
        'Hesperus','Kennebec Pass','Purgatory','Bayfield','Durango',
        'Ignacio','Bondad','Chicago Basin','Vallecito','Lemon'
    ]
    assert len({(point['lat'],point['lon']) for point in points}) == len(points)
    assert all(len(point.get('offset',[])) == 2 for point in points)
    assert all(-108.43 <= point['lon'] <= -107.25 and 36.96 <= point['lat'] <= 38.00 for point in points)


def test_rain_cannot_exceed_precip(prepared):
    _,m,g=prepared;g['rain'][0]=1
    with pytest.raises(ValueError,match='exceeds'):rrfs.validate_grid(g,m)


@pytest.mark.parametrize('delta,label',[(0,'Unchanged'),(.09,'Unchanged'),(.1,'Increased'),(-.1,'Decreased')])
def test_caption_is_short_and_compares_last_delivered_totals(prepared,delta,label):
    _,m,g=prepared;old=rrfs.basin_totals(g);new=deepcopy(old)
    for row in new.values():row['qpf']+=delta
    assert rrfs.caption(m,new,old)=='RRFS 84h totals: '+label+'.'
    assert rrfs.caption(m,new,None)=='RRFS 84h forecast.'


def test_caption_keeps_opposing_basin_changes_explicit(prepared):
    _,m,g=prepared;old=rrfs.basin_totals(g);new=deepcopy(old)
    ids=list(new);new[ids[0]]['rain']+=.2;new[ids[1]]['rain']-=.2
    assert rrfs.caption(m,new,old)=='RRFS 84h totals: Mixed changes.'


def test_written_summary_combines_liquid_trend_and_highest_snow(prepared,tmp_path):
    directory,manifest,grid=prepared
    state=tmp_path/'state.json'
    previous=rrfs.basin_totals(grid)
    state.write_text(json.dumps({'basin_totals':previous}))
    points=json.loads((rrfs.ROOT/'assets/rrfs/snow-points.json').read_text())['points']
    values=grid['snow']
    # Keep a valid full grid while making one named model cell the clear maximum.
    first=points[0]
    width=manifest['grid']['width'];radius=6378137
    west,south,east,north=manifest['grid']['bounds']
    xmin,xmax=(radius*math.radians(value) for value in (west,east))
    ymin,ymax=(radius*math.log(math.tan(math.pi/4+math.radians(value)/2)) for value in (south,north))
    x=radius*math.radians(first['lon']);y=radius*math.log(math.tan(math.pi/4+math.radians(first['lat'])/2))
    col=math.floor((x-xmin)/(xmax-xmin)*width)
    row=math.floor((ymax-y)/(ymax-ymin)*manifest['grid']['height'])
    values[row*width+col]=5.2
    (directory/'grid.json').write_text(json.dumps(grid))
    text=rrfs.written_summary(directory,state)
    assert 'basin precip/rain unchanged' in text
    assert 'modeled snow highest Hesperus 5.2"' in text


def test_delivery_slots_use_mountain_time_and_quiet_hours():
    assert rrfs.delivery_slot(NOW)=='2026-11-13 AM'
    assert rrfs.delivery_slot(NOW.replace(hour=13,minute=29)) is None
    assert rrfs.delivery_slot(NOW.replace(hour=13,minute=30))=='2026-11-13 AM'
    assert rrfs.delivery_slot(NOW+timedelta(hours=12))=='2026-11-13 PM'
    assert rrfs.delivery_slot(NOW+timedelta(hours=14)) is None


def test_upload_attach_and_deduplicate_only_after_success(prepared,monkeypatch):
    p,_,_=prepared;state=p/'state.json';posts=[]
    monkeypatch.setenv('GROUPME_BOT_ID','test-bot');monkeypatch.setenv('GROUPME_ACCESS_TOKEN','test-token')
    def post(url,**kwargs):
        posts.append((url,kwargs))
        return SimpleNamespace(ok=True,json=lambda:{'payload':{'url':'https://i.groupme.com/test.png'}})
    monkeypatch.setattr(rrfs.requests,'post',post)
    assert rrfs.send(p,state,NOW)
    assert posts[0][1]['headers']['X-Access-Token']=='test-token'
    assert posts[2][1]['json']['attachments']==[{'type':'image','url':'https://i.groupme.com/test.png'}]
    assert posts[3][1]['json']['attachments']==[{'type':'image','url':'https://i.groupme.com/test.png'}]
    assert json.loads(state.read_text())['basin_totals']==rrfs.basin_totals(prepared[2])
    assert not rrfs.send(p,state,NOW)
    assert len(posts)==4
    manifest=json.loads((p/'manifest.json').read_text())
    start=NOW.replace(hour=18)
    manifest.update(initialized=start.isoformat(),directory='2026111318')
    manifest['frames'][-1]['valid']=(start+timedelta(hours=84)).isoformat()
    (p/'manifest.json').write_text(json.dumps(manifest))
    assert rrfs.send(p,state,NOW+timedelta(hours=12))


@pytest.mark.parametrize('failure_step',[1,2])
def test_failed_upload_or_post_never_advances_delivery(prepared,monkeypatch,failure_step):
    p,_,_=prepared;state=p/'state.json';calls=[]
    monkeypatch.setenv('GROUPME_BOT_ID','test-bot');monkeypatch.setenv('GROUPME_ACCESS_TOKEN','test-token')
    def post(url,**kwargs):
        calls.append(url)
        return SimpleNamespace(ok=len(calls)!=failure_step,status_code=503,
                               json=lambda:{'payload':{'url':'https://i.groupme.com/test.png'}})
    monkeypatch.setattr(rrfs.requests,'post',post)
    with pytest.raises(RuntimeError,match='HTTP 503'):rrfs.send(p,state,NOW)
    assert not state.exists()


def test_missing_token_no_upload(prepared,monkeypatch):
    p,_,_=prepared
    monkeypatch.setenv('GROUPME_BOT_ID','test-bot');monkeypatch.delenv('GROUPME_ACCESS_TOKEN',raising=False)
    monkeypatch.setattr(rrfs.requests,'post',lambda *a,**k:pytest.fail('unauthorized upload'))
    with pytest.raises(RuntimeError,match='GROUPME_ACCESS_TOKEN'):rrfs.send(p,p/'state.json',NOW)


def test_fetch_uses_manifest_cycle_and_retries_publish_rollover(prepared,monkeypatch,tmp_path):
    _,m,g=prepared;urls=[]
    def get(url,**kwargs):
        urls.append(url)
        fail=len(urls)==2
        def check():
            if fail:raise rrfs.requests.HTTPError('publishing rollover')
        return SimpleNamespace(raise_for_status=check,json=lambda:m if 'manifest' in url else g)
    monkeypatch.setattr(rrfs.requests,'get',get)
    monkeypatch.setattr(rrfs,'GRID_HOURS',(84,))
    result=rrfs.fetch_forecast(tmp_path/'download',NOW,tmp_path/'state.json')
    assert result['directory']=='2026111306'
    assert len(urls)==4 and urls[-1].endswith('/2026111306/grid-084.json')


def test_rrfs_zero_display_totals_do_not_hide_reportable_rain_or_snow():
    rows = {
        'basins': {'one': {'qpf': 0.004, 'rain': 0.001}},
        'towns': {'Durango': {'qpf': 0, 'rain': 0}},
        'snow': {'Purgatory': {'snow': 0.04}},
    }
    profile = {'cycle': 'cycle', 'hours': {'84': rows}}
    assert rrfs.all_display_totals_zero(profile, 'cycle')
    rows['towns']['Durango']['rain'] = 0.009
    assert not rrfs.all_display_totals_zero(profile, 'cycle')
    rows['towns']['Durango']['rain'] = 0
    rows['snow']['Purgatory']['snow'] = 0.09
    assert not rrfs.all_display_totals_zero(profile, 'cycle')
    with pytest.raises(ValueError, match='does not match'):
        rrfs.all_display_totals_zero(profile, 'another-cycle')
