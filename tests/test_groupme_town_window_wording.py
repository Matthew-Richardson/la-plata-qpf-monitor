from datetime import datetime

from groupme_notify import late_signal_line, timing_line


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
