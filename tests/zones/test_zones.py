"""Invented positions, no user media. Oracles are civil zones and 2025 TZ rules.

The city labels describe where the synthetic coordinates fall. In particular,
Tromso, Kolkata and Kathmandu reject longitude bands as a substitute for zones.
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from photoflow.metadata import DateCandidate, decide_date, read_metadata
from photoflow.zones import zone_at
from synthetic_media import heic_bytes, jpeg_bytes, mov_bytes, tiff_bytes


@pytest.mark.parametrize('latitude,longitude,name,winter,summer', [
    (41.88, -87.63, 'America/Chicago', -360, -300),
    (48.85, 2.35, 'Europe/Paris', 60, 120),
    (69.65, 18.96, 'Europe/Oslo', 60, 120),
    (22.57, 88.36, 'Asia/Kolkata', 330, 330),
    (27.72, 85.32, 'Asia/Kathmandu', 345, 345),
    (0, -150, 'Etc/GMT+10', -600, -600),
    (0, 179.9, 'Etc/GMT-12', 720, 720),
    (0, -179.9, 'Etc/GMT+12', -720, -720),
    # Either side of the Arizona/Utah border, including its DST difference.
    (36.9, -114.05, 'America/Phoenix', -420, -420),
    (37.1, -114.05, 'America/Denver', -420, -360),
])
def test_real_boundary_zones_and_seasonal_offsets(latitude, longitude, name, winter, summer):
    zone = zone_at(latitude, longitude)
    assert zone.key == name
    assert datetime(2025, 1, 15, 12, tzinfo=zone).utcoffset() == timedelta(minutes=winter)
    assert datetime(2025, 7, 15, 12, tzinfo=zone).utcoffset() == timedelta(minutes=summer)


@pytest.mark.parametrize('position', [(90, 0), (-90, 0), (91, 0), (0, 181), (float('nan'), 0), (0, float('inf'))])
def test_no_unique_or_valid_zone_keeps_fallback(position):
    assert zone_at(*position) is None


def test_exact_date_line_has_one_deterministic_spelling():
    assert zone_at(0, 180).key == zone_at(0, -180).key == 'Etc/GMT+12'


@pytest.mark.parametrize('builder', [jpeg_bytes, heic_bytes])
def test_read_photo_position(builder):
    meta = read_metadata(builder(tiff_bytes(position=(48.85, 2.35))))
    assert (meta.latitude, meta.longitude) == (48.85, 2.35)


@pytest.mark.parametrize('mp4', [False, True])
def test_read_video_location(mp4):
    meta = read_metadata(mov_bytes(location='+48.8500+002.3500+30.0/', mp4_style_meta=mp4))
    assert (meta.latitude, meta.longitude) == (48.85, 2.35)


@pytest.mark.parametrize('location', ['nonsense', '+91.0+002.0/', '+48.85+200.0/', '+4851+00221/'])
def test_malformed_video_location_ignored(location):
    meta = read_metadata(mov_bytes(location=location))
    assert meta.latitude is None and meta.longitude is None


@pytest.mark.parametrize('month,hour', [(1, 18), (7, 17)])
def test_gps_zone_reconciles_photo_and_utc_source(month, hour):
    decision = decide_date([
        DateCandidate('exif', 'DateTimeOriginal', f'2025-{month:02}-15T12:00:00'),
        DateCandidate('icloud_asset_date', 'asset_date', f'2025-{month:02}-15T{hour}:00:00+00:00'),
    ], position=(41.88, -87.63), zone=ZoneInfo('Europe/Paris'))
    assert decision.confidence == 'high'
    assert decision.chosen == f'2025-{month:02}-15T12:00:00'
    assert 'America/Chicago' in decision.note


def _pair_at(wall, instant):
    return [
        DateCandidate('exif', 'DateTimeOriginal', wall),
        DateCandidate('icloud_asset_date', 'asset_date', instant),
    ]


def test_camera_on_home_time_abroad_keeps_the_agreeing_configured_zone():
    """Chicago clock, shot in Paris. 12:00 Chicago in January is 18:00Z."""
    decision = decide_date(
        _pair_at('2025-01-15T12:00:00', '2025-01-15T18:00:00+00:00'),
        position=(48.85, 2.35), zone=ZoneInfo('America/Chicago'),
    )
    assert decision.confidence == 'high'
    assert decision.chosen == '2025-01-15T12:00:00'
    assert 'configured timezone America/Chicago' in decision.note
    assert 'Europe/Paris' in decision.note


def test_position_agreeing_with_the_configured_zone_stays_high():
    decision = decide_date(
        _pair_at('2025-07-04T12:00:00', '2025-07-04T17:00:00+00:00'),
        position=(41.88, -87.63), zone=ZoneInfo('America/Chicago'),
    )
    assert decision.confidence == 'high'
    assert decision.chosen == '2025-07-04T12:00:00'
    assert 'America/Chicago' in decision.note


@pytest.mark.parametrize('instant,expected_zone', [
    ('2025-07-15T18:00:00+00:00', 'configured timezone America/Denver'),
    ('2025-07-15T19:00:00+00:00', 'GPS timezone America/Phoenix'),
])
def test_border_position_follows_whichever_zone_the_instant_confirms(instant, expected_zone):
    """Phoenix and Denver differ by an hour in July; the position is on the Phoenix side."""
    decision = decide_date(
        _pair_at('2025-07-15T12:00:00', instant),
        position=(36.9, -114.05), zone=ZoneInfo('America/Denver'),
    )
    assert decision.confidence == 'high'
    assert decision.chosen == '2025-07-15T12:00:00'
    assert expected_zone in decision.note


def test_no_instant_uses_the_position_zone():
    decision = decide_date(
        [DateCandidate('exif', 'DateTimeOriginal', '2025-07-15T12:00:00')],
        position=(48.85, 2.35), zone=ZoneInfo('America/Chicago'),
    )
    assert decision.chosen == '2025-07-15T12:00:00'
    assert decision.confidence == 'medium'
    assert 'GPS timezone Europe/Paris' in decision.note


def test_instant_confirming_neither_zone_uses_the_position_zone():
    decision = decide_date(
        _pair_at('2025-07-15T12:00:00', '2025-07-15T03:00:00+00:00'),
        position=(48.85, 2.35), zone=ZoneInfo('America/Chicago'),
    )
    assert decision.confidence != 'high'
    assert 'GPS timezone Europe/Paris' in decision.note
    assert 'no instant agrees' in decision.note


@pytest.mark.parametrize('source,key', [('exif', 'DateTimeOriginal'), ('quicktime', 'creationdate')])
def test_recorded_offset_unchanged(source, key):
    candidates = [DateCandidate(source, key, '2025-07-01T00:30:00+09:00')]
    assert decide_date(candidates, position=(48.85, 2.35)) == decide_date(candidates)


def test_no_gps_and_poles_keep_existing_decision():
    candidates = [DateCandidate('quicktime', 'mvhd', '2025-07-01T00:30:00+00:00')]
    existing = decide_date(candidates, zone=ZoneInfo('America/Chicago'))
    for position in [None, (90, 0), (-90, 0)]:
        assert decide_date(candidates, zone=ZoneInfo('America/Chicago'), position=position) == existing


def test_utc_video_becomes_local_wall_clock_and_preserves_evidence():
    candidates = [DateCandidate('quicktime', 'mvhd', '2025-06-30T22:30:00+00:00')]
    decision = decide_date(candidates, position=(48.85, 2.35))
    assert decision.chosen == '2025-07-01T00:30:00'
    assert decision.candidates[0].value == candidates[0].value
    assert 'Europe/Paris' in decision.note


def test_lookup_does_not_open_network(monkeypatch):
    import socket
    def forbidden(*args, **kwargs):
        raise AssertionError("offline lookup attempted a network call")
    monkeypatch.setattr(socket, 'socket', forbidden)
    assert zone_at(27.72, 85.32).key == 'Asia/Kathmandu'
