"""Offline synthetic replay for GroupMe wording and alert routing.

Run from the repo root: python -m scripts.replay_groupme_scenarios
No network calls, file writes, delivery-state changes, or GroupMe posts.
The matrix enumerates the selected categories, not all possible input values.
"""
import json, random, itertools, collections
from datetime import datetime, timedelta, timezone
import operational_monitor as op
import groupme_notify as g
now=datetime(2026,12,17,13,30,tzinfo=timezone.utc)
iso=lambda hours:(now+timedelta(hours=hours)).isoformat()
def case(w,snow,t,r,alert,map_state,seed=None):
 if seed: rng=random.Random(seed)
 q={'dry':0,'trace':.01,'late':.15,'wet':.7,'heavy':1.7}[w]
 p={k:dict(average_in=(q if i==(4 if w=='late' else 0) else 0),max_in=q if i==(4 if w=='late' else 0) else 0,valid_period=[iso(x),iso(y)]) for i,(k,x,y) in enumerate([('Day 1',0,24),('Day 2',24,48),('Day 3',48,72),('Days 4-5',72,120),('Days 6-7',120,168),('Days 1-7',0,168)])}
 p['Days 1-7'].update(average_in=q,max_in=q)
 report={'area_schema':'gauge-catchments-v1','periods':p,'gauge_catchments':{k:{'periods':{'Days 1-7':{'average_in':q}}} for k in g.WATCHED.values()}}
 if snow: report['snow']={'active':True,'periods':{'Day 1':[{'threshold_in':4,'minimum_probability_pct':snow}]}}
 ops={'rivers':{},'timing':{},'outlooks':{},'nws':{'alerts':[]}}
 old={'rivers':{},'timing':{},'outlooks':{},'nws':{'alerts':[]}}
 if t:
  td=lambda a,b,phase: {'window':{'start':iso(a),'end':iso(b),'phase':phase,'open_end':False}}
  for i,town in enumerate(('Durango','Bayfield','Ignacio')):
   a=18 if t!='late' else 110
   b=a+8+(i*4 if t=='split' else 0)
   ops['timing'][town]=td(a,b,'rain' if t=='rain' else 'snow')
   if t=='split': old['timing'][town]=td(a+8,b+8,'snow')
 if r!='missing':
  v=dict(cfs=405,time=iso(12),category='below action',stage_ft=3.8,issued=iso(-10),at_horizon=False,observed=False,forecast_hazard=False,baseline_cfs=405,baseline_time=iso(-1),baseline_category='below action')
  if r=='stale': v['issued']=iso(-40)
  if r=='rise': v['cfs']=550 if not seed else rng.randint(505,625)
  if r=='flood': v.update(cfs=1200,category='minor',stage_ft=6.2)
  if 'drop' in r: v.update(baseline_cfs=236,post_forecast_drop=dict(from_cfs=405,to_cfs=236,start=iso(-20),time=iso(-1)))
  ops['rivers']['lpvc2']=v
  ov=dict(v)
  if r=='new drop': ov.pop('post_forecast_drop')
  if r=='flood': ov.update(cfs=405,category='below action')
  if r=='rise': ov['cfs']=405
  old['rivers']['lpvc2']=ov
 if alert in ('flood warning','winter warning'):
  ops['nws']['alerts']=[dict(event='Flood Warning' if alert=='flood warning' else 'Winter Storm Warning',where='La Plata County',start=iso(0),end=iso(10),impact='Use caution on impacted routes.')]
 if alert in ('marginal','moderate'):
  k=iso(24);ops['outlooks'][k]=dict(level=1 if alert=='marginal' else 3,start=iso(0),end=k)
 changes=op.compare(ops,old,now)
 rrfs=map_state=='available'
 skip={'zero':'No RRFS map or table: displayed precipitation and snowfall totals round to zero.','beyond':'No RRFS map or table: forecast window is beyond RRFS.'}.get(map_state)
 reason='Synthetic comparison'
 mode=g.brief_mode(report,ops,reason,changes,now)
 rv=g.river_brief(ops,changes,now,mode) if g.river_notable(ops,changes,now) else ''
 inline=g.river_for_weather_lead(ops,changes,now,report,rv)
 out=g.weather_brief(report,ops,reason,changes,now,mode,rrfs_ready=rrfs,rrfs_skip=skip,inline_river=inline)
 if inline: rv=''
 data=g.decide(report,{},now=now)[1]
 future=g.decide(report,data,now=now)[0]
 new_signal=g.river_notable(ops,[],now) and not g.river_notable(old,[],now)
 return out,rv,changes,future,new_signal
axes=(['dry','trace','late','wet','heavy'],[0,10,40,70],['','rain','snow','split','late'],['missing','steady','stale','rise','flood','new drop','old drop'],['','marginal','moderate','flood warning','winter warning'],['available','zero','beyond','unavailable'])
counts=collections.Counter(); examples={}; errors={}
def run(x,seed=None):
 try: text,rv,ch,reason,new=case(*x,seed=seed)
 except Exception as e: errors.setdefault(type(e).__name__+': '+str(e),x);return
 w,s,t,r,a,m=x
 def flag(k): counts[k]+=1;examples.setdefault(k,{'inputs':x,'text':text,'river':rv,'changes':ch,'weather_reason':reason,'new_river':new})
 counts['checked']+=1
 if 'River guidance incomplete.' in text: flag('generic river line')
 if r=='old drop' and 'observed flow fell' in text: flag('old drop repeats')
 if a.endswith('warning') and not(ch or reason or new): flag('new warning alone has no send reason')
 if t in ('snow','late') and r in ('steady','missing','stale') and not a and 'Essentially dry' in text: flag('dry summary can hide an NWS snow window')
 if a in ('marginal','moderate') and text.count('excessive-rain risk')>1: flag('risk is repeated')
 if (r in ('flood','new drop') and rv and ('observed flow fell' in text or 'flood stage' in text)): flag('river line and weather lead both carry the same event')
 if len(g.message_parts(text))>1: flag('summary splits')
 if rv and len(g.message_parts(rv))>1: flag('river splits')
def main():
    for x in itertools.product(*axes):
        run(x)
    grid_count=counts['checked']
    rng=random.Random(20261217)
    for i in range(500):
        run(tuple(rng.choice(axis) for axis in axes),i+1)
    print(json.dumps(dict(matrix=grid_count, counts=counts, errors=errors, examples=examples),
                     ensure_ascii=False, indent=1))
    return bool(errors)


if __name__ == '__main__':
    raise SystemExit(main())