from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import rrfs_image as rrfs


NOW = datetime(2026, 12, 2, 14, tzinfo=timezone.utc)


def manifest(cycle='2026120112', end_offset=70):
    start = datetime.strptime(cycle, '%Y%m%d%H').replace(tzinfo=timezone.utc)
    return {
        'initialized': start.isoformat(),
        'directory': cycle,
        'completeThroughHour': 84,
        'frames': [{'hour': 84, 'valid': (start+timedelta(hours=84)).isoformat()}],
    }


def test_notice_confirms_previous_image_is_newest_available(tmp_path, monkeypatch):
    state = tmp_path/'state.json'
    state.write_text(json.dumps({'cycle': '2026120112'}))
    posts = []
    monkeypatch.setattr(rrfs, 'fetch_latest_manifest', lambda: manifest())
    monkeypatch.setattr(rrfs, 'post_text', posts.append)
    assert rrfs.send_current_notice(state, NOW)
    assert posts == ['RRFS: Previous image remains the newest available on the LPC RRFS feed; no replacement image posted.']
    assert not rrfs.send_current_notice(state, NOW)


def test_notice_never_claims_old_image_when_newer_manifest_exists(tmp_path, monkeypatch):
    state = tmp_path/'state.json'
    state.write_text(json.dumps({'cycle': '2026120112'}))
    posts = []
    monkeypatch.setattr(rrfs, 'fetch_latest_manifest', lambda: manifest('2026120200'))
    monkeypatch.setattr(rrfs, 'post_text', posts.append)
    assert not rrfs.send_current_notice(state, NOW)
    assert posts == []


def test_notice_labels_expired_guidance(tmp_path, monkeypatch):
    now = datetime(2026, 12, 6, 14, tzinfo=timezone.utc)
    state = tmp_path/'state.json'
    state.write_text(json.dumps({'cycle': '2026120112'}))
    posts = []
    monkeypatch.setattr(rrfs, 'fetch_latest_manifest', lambda: manifest())
    monkeypatch.setattr(rrfs, 'post_text', posts.append)
    assert rrfs.send_current_notice(state, now)
    assert posts == ['RRFS: No current cycle available; the previous image has expired and was not reposted.']


def test_fetch_latest_manifest_rejects_incomplete_cycle(monkeypatch):
    incomplete = manifest()
    incomplete['completeThroughHour'] = 81
    monkeypatch.setattr(
        rrfs.requests,
        'get',
        lambda *args, **kwargs: SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: incomplete,
        ),
    )
    try:
        rrfs.fetch_latest_manifest()
    except ValueError as exc:
        assert '84-hour' in str(exc)
    else:
        raise AssertionError('incomplete cycle should not support a current-image notice')


def test_comparison_profile_uses_last_different_published_run(tmp_path):
    profiles = tmp_path/'profiles.json'
    profiles.write_text(json.dumps({'profiles': [
        {'cycle': '2026120112'}, {'cycle': '2026120206'}
    ]}))
    assert rrfs.select_comparison_profile(profiles, '2026120206') == {'cycle': '2026120112'}


def test_comparison_profile_is_absent_without_history(tmp_path):
    assert rrfs.select_comparison_profile(tmp_path/'missing.json', '2026120206') is None
