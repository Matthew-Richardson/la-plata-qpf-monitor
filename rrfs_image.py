"""Render current RRFS guidance and deliver one image per local morning/evening slot."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests
from PIL import Image

ROOT = Path(__file__).resolve().parent
BASE = 'https://matthew-richardson.github.io/LPC_rrfs/data'
LOCAL = ZoneInfo('America/Denver')
IMAGE = 'LPC_RRFS_precip_vs_rain_preview.png'
TABLE_IMAGE = 'LPC_RRFS_daily_period_totals.png'
GRID_HOURS = (24, 48, 72, 84)
MAX_AGE = timedelta(hours=18)


class ManifestFreshnessError(ValueError):
    """Raised when the published RRFS cycle is not safe to deliver."""


def timestamp(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('RRFS time lacks timezone')
    return result.astimezone(timezone.utc)


def manifest_period(manifest):
    start = timestamp(manifest['initialized'])
    end = timestamp(manifest['frames'][-1]['valid'])
    if manifest['completeThroughHour'] != 84 or manifest['frames'][-1]['hour'] != 84 or end-start != timedelta(hours=84):
        raise ValueError('RRFS forecast is not a complete 84-hour run')
    if not re.fullmatch(r'\d{10}', manifest['directory']) or manifest['directory'] != start.strftime('%Y%m%d%H'):
        raise ValueError('RRFS directory and initialization disagree')
    return start, end


def validate_manifest(manifest, now):
    start, end = manifest_period(manifest)
    age = now-start
    reasons = []
    if age < timedelta(0):
        reasons.append(f'future-dated by {-age}')
    elif age > MAX_AGE:
        reasons.append(f'stale by {age-MAX_AGE} (age {age}, limit {MAX_AGE})')
    if end <= now:
        reasons.append(f'expired {now-end} ago')
    if reasons:
        details = (
            f"directory={manifest.get('directory', 'missing')}, "
            f"initialized={start.isoformat()}, forecast_end={end.isoformat()}, "
            f"checked={now.isoformat()}"
        )
        raise ManifestFreshnessError(
            'RRFS run is '+', '.join(reasons)+'; image withheld; '+details
        )
    grid = manifest['grid']
    reference = json.loads((ROOT/'assets/rrfs/watershed-weights.json').read_text())['grid']
    if any(grid[key] != reference[key] for key in ('width', 'height', 'bounds')):
        raise ValueError('RRFS grid changed; watershed weights need rebuilding')
    return start, end


def validate_grid(grid, manifest):
    size = manifest['grid']['width'] * manifest['grid']['height']
    for field in ('qpf', 'rain', 'snow'):
        values = grid[field]
        if len(values) != size or any(not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0 for v in values):
            raise ValueError('Missing or invalid RRFS '+field+' grid')
    if any(rain > total + .02 for total, rain in zip(grid['qpf'], grid['rain'])):
        raise ValueError('RRFS rainfall exceeds total precipitation')


def fetch_latest_manifest():
    response = requests.get(
        BASE+'/manifest.json',
        params={'t': datetime.now(timezone.utc).timestamp()},
        timeout=45,
    )
    response.raise_for_status()
    manifest = response.json()
    manifest_period(manifest)
    return manifest


def fetch_grid(cycle, hour):
    """Fetch one cumulative RRFS grid from the published cycle archive."""
    response = requests.get(BASE+f'/{cycle}/grid-{hour:03d}.json', timeout=45)
    response.raise_for_status()
    return response.json()


def comparison_cycle(state, current_cycle):
    """Choose the last successfully posted model cycle different from current."""
    if state.get('cycle') and state['cycle'] != current_cycle:
        return state['cycle'], state.get('forecast_start')
    return state.get('previous_cycle'), state.get('previous_forecast_start')


def fetch_comparison(destination, manifest, state_path):
    """Download prior-run cumulative grids aligned to current daily boundaries."""
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    cycle, initialized = comparison_cycle(state, manifest['directory'])
    comparison = {'cycle': cycle, 'initialized': initialized, 'boundaries': {}}
    if not cycle:
        (destination/'comparison.json').write_text(json.dumps(comparison))
        return
    prior_start = timestamp(initialized) if initialized else datetime.strptime(cycle, '%Y%m%d%H').replace(tzinfo=timezone.utc)
    current_start = timestamp(manifest['initialized'])
    offset = int((current_start-prior_start).total_seconds()/3600)
    for boundary in (0,)+GRID_HOURS:
        prior_hour = offset+boundary
        if prior_hour == 0:
            comparison['boundaries'][str(boundary)] = {'hour': 0, 'file': None}
        elif 0 < prior_hour <= 84 and prior_hour % 3 == 0:
            try:
                grid = fetch_grid(cycle, prior_hour)
                validate_grid(grid, manifest)
            except (requests.RequestException, ValueError) as exc:
                print(f'Prior RRFS grid unavailable for f{prior_hour:03d}: {exc}', file=sys.stderr)
                continue
            filename = f'comparison-grid-{prior_hour:03d}.json'
            (destination/filename).write_text(json.dumps(grid))
            comparison['boundaries'][str(boundary)] = {'hour': prior_hour, 'file': filename}
    (destination/'comparison.json').write_text(json.dumps(comparison))


def fetch_forecast(destination, now, state_path):
    destination.mkdir(parents=True, exist_ok=True)
    # A publishing rollover may remove the old run between these two reads.
    # Briefly retry a stale manifest so a just-publishing cycle can replace it.
    for attempt in range(3):
        try:
            checked = now
            response = requests.get(
                BASE+'/manifest.json',
                params={'t': f'{datetime.now(timezone.utc).timestamp()}-{attempt}'},
                timeout=45,
            )
            response.raise_for_status()
            manifest = response.json()
            validate_manifest(manifest, checked)
            grids = {}
            for hour in GRID_HOURS:
                grid = fetch_grid(manifest['directory'], hour)
                validate_grid(grid, manifest)
                grids[hour] = grid
            (destination/'manifest.json').write_text(json.dumps(manifest))
            (destination/'grid.json').write_text(json.dumps(grids[84]))
            for hour, grid in grids.items():
                (destination/f'grid-{hour:03d}.json').write_text(json.dumps(grid))
            fetch_comparison(destination, manifest, state_path)
            return manifest
        except ManifestFreshnessError as exc:
            if attempt == 2:
                raise
            print(f'{exc}; retrying manifest in 10 seconds', file=sys.stderr)
            time.sleep(10)
        except requests.HTTPError:
            if attempt == 2:
                raise


def render(destination, state_path, now):
    destination.mkdir(parents=True, exist_ok=True)
    (destination/IMAGE).unlink(missing_ok=True)
    (destination/TABLE_IMAGE).unlink(missing_ok=True)
    manifest = fetch_forecast(destination, now, state_path)
    subprocess.run([sys.executable, str(ROOT/'scripts/render_rrfs_comparison.py'), str(destination)], check=True)
    subprocess.run([sys.executable, str(ROOT/'scripts/render_rrfs_daily_table.py'), str(destination)], check=True)
    for filename in (IMAGE, TABLE_IMAGE):
        with Image.open(destination/filename) as image:
            image.verify()
    return manifest


def delivery_slot(now):
    local = now.astimezone(LOCAL)
    minutes = local.hour*60 + local.minute
    if minutes < 6*60+30 or minutes >= 21*60:
        return None
    return local.strftime('%Y-%m-%d') + (' PM' if minutes >= 18*60+30 else ' AM')


def basin_totals(grid):
    """Track the same displayed 84-hour basin totals as the posted map."""
    basins=json.loads((ROOT/'assets/rrfs/watershed-weights.json').read_text())['basins']
    return {b['id']:{field:round(sum(grid[field][i]*w for i,w in b['samples'])/
                                sum(w for _,w in b['samples']),4)
                     for field in ('qpf','rain')} for b in basins}


def caption(manifest, current=None, previous=None):
    if not current or not previous or set(current)!=set(previous):
        return 'RRFS 84h forecast.'
    differences=[current[b][f]-previous[b][f] for b in current for f in ('qpf','rain')]
    up=any(d>=.10-1e-9 for d in differences)
    down=any(d<=-.10+1e-9 for d in differences)
    label='Mixed changes' if up and down else 'Increased' if up else 'Decreased' if down else 'Unchanged'
    return 'RRFS 84h totals: '+label+'.'


def post_text(text):
    bot = os.environ.get('GROUPME_BOT_ID')
    if not bot:
        raise RuntimeError('RRFS status message requires GitHub Actions secret GROUPME_BOT_ID')
    response = requests.post(
        'https://api.groupme.com/v3/bots/post',
        json={'bot_id': bot, 'text': text},
        timeout=30,
    )
    if not response.ok:
        raise RuntimeError(f'GroupMe RRFS status post failed (HTTP {response.status_code})')


def upload_image(path, token):
    with Image.open(path) as image:
        image.verify()
    response = requests.post(
        'https://image.groupme.com/pictures',
        headers={'X-Access-Token': token, 'Content-Type': 'image/png'},
        data=path.read_bytes(),
        timeout=60,
    )
    if not response.ok:
        raise RuntimeError(f'GroupMe image upload failed for {path.name} (HTTP {response.status_code})')
    url = response.json()['payload']['url']
    if urlparse(url).scheme != 'https' or urlparse(url).hostname != 'i.groupme.com':
        raise ValueError('GroupMe returned an unexpected image URL')
    return url


def post_image(bot, text, url, label):
    response = requests.post(
        'https://api.groupme.com/v3/bots/post',
        json={'bot_id': bot, 'text': text, 'attachments': [{'type': 'image', 'url': url}]},
        timeout=30,
    )
    if not response.ok:
        raise RuntimeError(f'GroupMe {label} post failed (HTTP {response.status_code})')


def send_current_notice(state_path, now, force=False):
    """Explain a withheld image only when the prior post is still the newest cycle."""
    slot = delivery_slot(now)
    if slot is None:
        print('RRFS status: outside daytime delivery window')
        return False
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    if not force and state.get('last_current_notice_slot') == slot:
        print('RRFS status already delivered for '+slot)
        return False
    previous_cycle = state.get('cycle')
    if not previous_cycle:
        print('RRFS status withheld: no successfully posted image baseline')
        return False
    manifest = fetch_latest_manifest()
    if manifest['directory'] != previous_cycle:
        print('RRFS status withheld: latest manifest does not match the previously posted image')
        return False
    _, end = manifest_period(manifest)
    if end <= now:
        message = 'RRFS: No current cycle available; the previous image has expired and was not reposted.'
    else:
        message = 'RRFS: Previous image remains the newest available on the LPC RRFS feed; no replacement image posted.'
    post_text(message)
    state.update(last_current_notice_slot=slot, last_current_notice_at=now.isoformat())
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2)+'\n')
    print('RRFS status delivered for '+slot)
    return True


def send(destination, state_path, now, force=False):
    slot = delivery_slot(now)
    if slot is None:
        print('RRFS image: outside daytime delivery window')
        return False
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    if not force and state.get('last_sent_slot') == slot:
        print('RRFS image already delivered for '+slot)
        return False
    manifest = json.loads((destination/'manifest.json').read_text())
    validate_manifest(manifest, now)
    grid=json.loads((destination/'grid.json').read_text())
    validate_grid(grid, manifest)
    totals=basin_totals(grid)
    bot = os.environ.get('GROUPME_BOT_ID')
    token = os.environ.get('GROUPME_ACCESS_TOKEN')
    if not bot or not token:
        raise RuntimeError('RRFS image requires GitHub Actions secrets GROUPME_BOT_ID and GROUPME_ACCESS_TOKEN; text delivery is unchanged')
    map_url = upload_image(destination/IMAGE, token)
    table_url = upload_image(destination/TABLE_IMAGE, token)
    post_image(bot, caption(manifest, totals, state.get('basin_totals')), map_url, 'RRFS map')
    post_image(bot, 'RRFS daily period totals; arrows show change from the previous model run.', table_url, 'RRFS daily table')
    prior_cycle = state.get('cycle')
    prior_start = state.get('forecast_start')
    if prior_cycle and prior_cycle != manifest['directory']:
        state.update(previous_cycle=prior_cycle, previous_forecast_start=prior_start)
    state.update(last_sent_slot=slot, cycle=manifest['directory'], sent_at=now.isoformat(), image_url=map_url,
                 table_image_url=table_url, basin_totals=totals, forecast_start=manifest['initialized'],
                 forecast_end=manifest['frames'][-1]['valid'])
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2)+'\n')
    print('RRFS image delivered for '+slot)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('render', 'send', 'notice-current'))
    parser.add_argument('--directory', type=Path, default=ROOT/'data/rrfs-map')
    parser.add_argument('--state', type=Path, default=ROOT/'data/rrfs_image_state.json')
    parser.add_argument('--force', action='store_true')
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    if args.command == 'render':
        render(args.directory, args.state, now)
    elif args.command == 'notice-current':
        send_current_notice(args.state, now, force=args.force)
    else:
        send(args.directory, args.state, now, force=args.force)


if __name__ == '__main__':
    main()
