"""Render daily RRFS precipitation, rain and snowfall totals with run-to-run arrows."""
from datetime import datetime, timedelta
import json
import math
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np


ROOT = Path(sys.argv[1]).resolve()
REPO = Path(__file__).resolve().parents[1]
ASSETS = REPO/'assets'/'rrfs'
OUT = ROOT/'LPC_RRFS_daily_period_totals.png'
LOCAL = ZoneInfo('America/Denver')
BOUNDARIES = (0, 24, 48, 72, 84)
TOWNS = {
    'Durango': (-107.8801, 37.2753),
    'Bayfield': (-107.5981, 37.2256),
    'Ignacio': (-107.6330, 37.1150),
}
SYMBOLS = {'up': '↑', 'down': '↓', 'steady': '→', 'unavailable': '—'}


def timestamp(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def zero(size):
    return {field: np.zeros(size) for field in ('qpf', 'rain', 'snow')}


def load_grid(path):
    source = json.loads(path.read_text())
    return {field: np.asarray(source[field], dtype=float) for field in ('qpf', 'rain', 'snow')}


def periods(boundary_grids):
    result = []
    for start, end in zip(boundary_grids, boundary_grids[1:]):
        if start is None or end is None:
            result.append(None)
        else:
            result.append({field: np.maximum(end[field]-start[field], 0) for field in start})
    return result


def direction(current, previous, decimals):
    if previous is None:
        return ['unavailable']*len(current)
    result = []
    for new, old in zip(current, previous):
        new, old = round(new, decimals), round(old, decimals)
        result.append('up' if new > old else 'down' if new < old else 'steady')
    return result


def weighted(values, samples):
    total = sum(weight for _, weight in samples)
    return sum(values[index]*weight for index, weight in samples)/total


def model_cell(values, lon, lat, grid):
    width, height = grid['width'], grid['height']
    xmin, ymin, xmax, ymax = grid['extent3857']
    radius = 6378137
    x = radius*math.radians(lon)
    y = radius*math.log(math.tan(math.pi/4+math.radians(lat)/2))
    col = math.floor((x-xmin)/(xmax-xmin)*width)
    row = math.floor((ymax-y)/(ymax-ymin)*height)
    return values[row*width+col]


def liquid_text(values, trends):
    return f'P {SYMBOLS[trends[0]]} {values[0]:.2f} / R {SYMBOLS[trends[1]]} {values[1]:.2f}'


def add_table(ax, title, subtitle, headers, rows, first_label, first_width=.23):
    ax.axis('off')
    ax.text(0, 1.025, title, transform=ax.transAxes, fontsize=16, fontweight='bold', color='#15324b', va='bottom')
    ax.text(1, 1.025, subtitle, transform=ax.transAxes, fontsize=10, color='#5c6e7d', va='bottom', ha='right')
    widths = [first_width]+[(1-first_width)/4]*4
    table = ax.table(cellText=rows, colLabels=[first_label]+headers, colWidths=widths,
                     cellLoc='center', colLoc='center', bbox=[0, 0, 1, .98])
    table.auto_set_font_size(False)
    table.set_fontsize(10.5)
    for (row, col), item in table.get_celld().items():
        item.set_edgecolor('#a9b9c5')
        item.set_linewidth(.75)
        if row == 0:
            item.set_facecolor('#214f68')
            item.get_text().set_color('white')
            item.get_text().set_fontweight('bold')
            item.get_text().set_fontsize(9.6)
        elif col == 0:
            item.set_facecolor('#3e6d82')
            item.get_text().set_color('white')
            item.get_text().set_fontweight('bold')
            item.get_text().set_ha('left')
            item.PAD = .08
        else:
            item.set_facecolor('#ffffff' if row % 2 else '#f5f8fa')
            item.get_text().set_color('#1d3448')


manifest = json.loads((ROOT/'manifest.json').read_text())
grid_spec = manifest['grid']
size = grid_spec['width']*grid_spec['height']
features = json.loads((ASSETS/'watersheds.geojson').read_text())['features']
names = {feature['properties']['id']: feature['properties']['shortName'] for feature in features}
basins = json.loads((ASSETS/'watershed-weights.json').read_text())['basins']
snow_points = json.loads((ASSETS/'snow-points.json').read_text())['points']


def profile_metrics(grid):
    return {
        'basins': {
            basin['id']: {field: weighted(grid[field], basin['samples']) for field in ('qpf', 'rain')}
            for basin in basins
        },
        'towns': {
            name: {field: model_cell(grid[field], lon, lat, grid_spec) for field in ('qpf', 'rain')}
            for name, (lon, lat) in TOWNS.items()
        },
        'snow': {
            point['name']: {'snow': model_cell(grid['snow'], point['lon'], point['lat'], grid_spec)}
            for point in snow_points
        },
    }


current_boundaries = [zero(size)]+[load_grid(ROOT/f'grid-{hour:03d}.json') for hour in BOUNDARIES[1:]]
current_periods = periods(current_boundaries)
current_profile = {
    'cycle': manifest['directory'],
    'initialized': manifest['initialized'],
    'hours': {'0': profile_metrics(zero(size))},
}
for hour in range(3, 85, 3):
    current_profile['hours'][str(hour)] = profile_metrics(load_grid(ROOT/f'grid-{hour:03d}.json'))
(ROOT/'current-profile.json').write_text(json.dumps(current_profile))

comparison_path = ROOT/'comparison.json'
comparison = json.loads(comparison_path.read_text()) if comparison_path.exists() else {}
current_start_utc = timestamp(manifest['initialized'])
comparison_start_utc = timestamp(comparison['initialized']) if comparison.get('initialized') else None
comparison_offset = None if comparison_start_utc is None else int((current_start_utc-comparison_start_utc).total_seconds()/3600)


def prior_period(section, name, field, start_hour, end_hour):
    if comparison_offset is None:
        return None
    start = comparison_offset+start_hour
    end = comparison_offset+end_hour
    try:
        first = comparison['hours'][str(start)][section][name][field]
        last = comparison['hours'][str(end)][section][name][field]
    except (KeyError, TypeError):
        return None
    return max(last-first, 0)

basin_rows = []
for basin in basins:
    row = [names[basin['id']].replace(' · Lemon', ' / Lemon').replace(' / Durango', '').replace(' / Hesperus', '')]
    for index, current in enumerate(current_periods):
        values = tuple(weighted(current[field], basin['samples']) for field in ('qpf', 'rain'))
        prior_values = tuple(prior_period('basins', basin['id'], field, BOUNDARIES[index], BOUNDARIES[index+1]) for field in ('qpf', 'rain'))
        prior = None if any(value is None for value in prior_values) else prior_values
        row.append(liquid_text(values, direction(values, prior, 2)))
    basin_rows.append(row)

town_rows = []
for name, (lon, lat) in TOWNS.items():
    row = [name]
    for index, current in enumerate(current_periods):
        values = tuple(model_cell(current[field], lon, lat, grid_spec) for field in ('qpf', 'rain'))
        prior_values = tuple(prior_period('towns', name, field, BOUNDARIES[index], BOUNDARIES[index+1]) for field in ('qpf', 'rain'))
        prior = None if any(value is None for value in prior_values) else prior_values
        row.append(liquid_text(values, direction(values, prior, 2)))
    town_rows.append(row)

snow_rows = []
for point in snow_points:
    row = [point['name']]
    for index, current in enumerate(current_periods):
        value = model_cell(current['snow'], point['lon'], point['lat'], grid_spec)
        prior_value = prior_period('snow', point['name'], 'snow', BOUNDARIES[index], BOUNDARIES[index+1])
        prior = None if prior_value is None else (prior_value,)
        trend = direction((value,), prior, 1)[0]
        row.append(f'{SYMBOLS[trend]} {value:.1f}')
    snow_rows.append(row)

start = timestamp(manifest['initialized']).astimezone(LOCAL)
ends = [start+timedelta(hours=hour) for hour in BOUNDARIES]
headers = []
for period_start, period_end in zip(ends, ends[1:]):
    hours = int((period_end-period_start).total_seconds()/3600)
    headers.append(
        f'{period_end.strftime("%A · %b %-d").upper()}\n'
        f'{period_start.strftime("%a %-I %p")}–{period_end.strftime("%a %-I %p")}\n{hours} hours'
    )

comparison_label = comparison.get('cycle')
if comparison_label:
    comparison_start = timestamp(comparison.get('initialized') or datetime.strptime(comparison_label, '%Y%m%d%H').isoformat())
    comparison_note = f'Arrows compare this run with the previous published {comparison_start.strftime("%b %-d %HZ")} run for identical valid-time windows.'
else:
    comparison_note = 'No prior published model run was available; arrows are omitted until a comparison can be made.'

fig = plt.figure(figsize=(16, 18), facecolor='#edf3f6')
gs = fig.add_gridspec(3, 1, height_ratios=[8.8, 4.3, 10.1], left=.035, right=.985, top=.84, bottom=.055, hspace=.10)
fig.text(.5, .965, 'La Plata County RRFS · Daily Period Totals', ha='center', va='top', fontsize=27, fontweight='bold', color='#15324b')
fig.text(.5, .925, f'Model start: {start.strftime("%A, %B %-d at %-I %p %Z")} · forecast through {ends[-1].strftime("%A, %B %-d at %-I %p %Z")}', ha='center', fontsize=13.2, color='#40566b')
fig.text(.5, .898, 'Exact model periods · P = total precipitation/liquid equivalent · R = estimated rain with modeled snow removed', ha='center', fontsize=11.2, color='#5c6e7d')
fig.text(.5, .873, '↑ increased   ·   ↓ decreased   ·   → steady   ·   — prior run lacks the complete matching period', ha='center', fontsize=10.4, fontweight='bold', color='#435c70')
fig.text(.5, .852, comparison_note, ha='center', fontsize=9.4, color='#687987')

add_table(fig.add_subplot(gs[0]), 'Basin averages', 'Each cell: P / R in inches', headers, basin_rows, 'Drainage')
add_table(fig.add_subplot(gs[1]), 'Town-center model cells', 'Each cell: P / R in inches', headers, town_rows, 'Location')
add_table(fig.add_subplot(gs[2]), 'Modeled snowfall', 'Point values in inches; approximately 3 km model cells', headers, snow_rows, 'Location')
fig.text(.5, .025, 'RRFS model guidance—not observations or an official warning. Rain estimates can retain freezing rain or mixed precipitation. Snow is new modeled snowfall, not snow depth.', ha='center', fontsize=9.3, color='#536775')
fig.savefig(OUT, dpi=160, facecolor=fig.get_facecolor())
print(OUT)
