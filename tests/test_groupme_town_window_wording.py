from datetime import datetime

import groupme_notify
from groupme_notify import late_rrfs_skip_line, late_signal_line, timing_line


def test_snow_windows_group_towns_by_end_without_first_town_change_note():
    now = datetime.fromisoformat("2026-12-16T06:32:42-07:00")
    timing = {
        town: {"window": dict(start="2026-12-21T23:00:00-07:00",
                              end=f"2026-12-22T{hour}:00:00-07:00",
                              phase="snow", open_end=False)}
        for town, hour in {"Durango": 17, "Bayfield": 17, "Ignacio": 11}.items()
    }
    changes = [f"{town}: NWS likely precipitation window added" for town in timing]
    text = timing_line({"timing": timing}, now, changes)
    assert text == (
        "NWS now shows: Snow likely late Monday night, with the higher-chance window "
        "into Tuesday morning near Ignacio and Tuesday afternoon near Durango and Bayfield."
    )


def test_extended_outlook_distinguishes_wpc_period_and_rrfs_horizon():
    text = late_signal_line(
        dict(start="2026-12-21T12:00:00+00:00", end="2026-12-23T12:00:00+00:00",
             average=0.164, maximum=0.5),
        "2026-12-19T18:00:00+00:00",
    )
    assert "0.16 in countywide" in text
    assert "0.50 in liquid equivalent" in text
    assert "WPC outlook period" in text
    assert "model run ends Saturday morning" in text


def test_river_led_post_groups_shifted_towns_and_explains_verified_skip(monkeypatch):
    now = datetime.fromisoformat("2026-12-16T18:32:42-07:00")
    timing = {
        town: {"window": dict(start="2026-12-21T17:00:00-07:00",
                              end=f"2026-12-22T{hour:02d}:00:00-07:00",
                              phase="snow", open_end=False)}
        for town, hour in {"Durango": 5, "Bayfield": 11, "Ignacio": 5}.items()
    }
    changes = [f"{town} NWS timing: prior window → current window" for town in timing]
    periods = {
        label: dict(average_in=0.148 if label == "Days 6-7" else 0,
                    valid_period=["2026-12-16T12:00:00Z", "2026-12-23T12:00:00Z"])
        for label in ("Day 1", "Day 2", "Day 3", "Days 4-5", "Days 6-7", "Days 1-7")
    }
    monkeypatch.setattr(groupme_notify, "hazard_lead", lambda *args: (
        "rivers", "Los Pinos below Vallecito: observed flow fell to 239 cfs."
    ))
    text = groupme_notify.weather_brief(
        {"periods": periods}, {"timing": timing},
        "River / flood / timing change", changes, now, mode="storm tracking",
        river_follow=True, rrfs_skip=late_rrfs_skip_line("2026-12-20T06:00:00Z"),
    )
    assert "Summary: Los Pinos below Vallecito" in text
    assert ("NWS now shows: Snow likely Monday evening, with the higher-chance window into "
            "early Tuesday morning near Durango and Ignacio and Tuesday morning near Bayfield.") in text
    assert "NWS timing:" not in text
    assert "Current RRFS map/table unavailable" not in text
    assert "verified model run ends late Saturday night, before the WPC outlook period" in text


def test_changed_event_still_describes_unchanged_town():
    now = datetime.fromisoformat("2026-12-17T18:28:00-07:00")
    timing = {
        town: {"window": dict(start="2026-12-21T17:00:00-07:00",
                              end=f"2026-12-22T{hour:02d}:00:00-07:00",
                              phase="snow", open_end=False)}
        for town, hour in {"Durango": 5, "Bayfield": 11, "Ignacio": 5}.items()
    }
    changes = [f"{town} NWS timing: prior window → current window"
               for town in ("Bayfield", "Ignacio")]
    text = timing_line({"timing": timing}, now, changes, changed_only=True)
    assert text == (
        "NWS: Snow likely Monday evening, with the higher-chance window into "
        "early Tuesday morning near Durango and Ignacio and Tuesday morning near Bayfield."
    )
    # A different, unchanged storm shouldn't be pulled into the timing update.
    timing["Durango"]["window"].update(start="2026-12-20T17:00:00-07:00",
                                      end="2026-12-21T05:00:00-07:00")
    assert "Durango" not in timing_line({"timing": timing}, now, changes, changed_only=True)


def test_zero_rrfs_skip_explains_coverage_before_the_snow_window():
    now = datetime.fromisoformat("2026-12-17T18:28:00-07:00")
    snow = {"timing": {"Durango": {"window": {
        "start": "2026-12-21T17:00:00-07:00",
        "end": "2026-12-22T05:00:00-07:00", "phase": "snow",
    }}}}
    line = groupme_notify.zero_rrfs_skip_line("2026-12-21T06:00:00Z", snow, now)
    assert line == (
        "No RRFS map or table: the verified run ends Sun 12/20 at 11:00 PM MST, "
        "before the NWS snow window."
    )
    overlap = groupme_notify.zero_rrfs_skip_line("2026-12-22T06:00:00Z", snow, now)
    assert "through Mon 12/21 at 11:00 PM MST" in overlap
    assert "before the NWS" not in overlap and "full WPC or NWS outlook" in overlap
    assert "verified run ends" not in groupme_notify.zero_rrfs_skip_line(None, snow, now)
