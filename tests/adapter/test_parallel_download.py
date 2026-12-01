"""Offline conservation, owner confinement, backpressure and cancellation."""
from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path

import pytest

from photoflow.catalog import Catalog
from photoflow.cli import staging_name
from photoflow.icloud.adapter import AccountRef, ICloudAdapter
from photoflow.icloud.fake import FakeSource, make_record_pair
from photoflow.icloud.reasons import Reason
from photoflow.icloud.records import project_asset
from photoflow.icloud.transfers import DownloadPool
from photoflow.stop import stopping_with
from test_diag_fields import APRIL, RecordingSink, in_april


class OwnerSink(RecordingSink):
    def __init__(self):
        super().__init__()
        self.owner = threading.get_ident()

    def emit(self, event, fields):
        assert threading.get_ident() == self.owner
        super().emit(event, fields)


class ExercisedSource(FakeSource):
    def __init__(self, *args, workers=1, stop=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.owner = threading.get_ident()
        self.barrier = threading.Barrier(workers) if workers > 1 else None
        self.calls = []
        self.closed = []
        self.stop = stop

    def iter_records(self):
        assert threading.get_ident() == self.owner
        yield from super().iter_records()

    def transfer_source(self):
        assert threading.get_ident() == self.owner
        return super().transfer_source()

    def refresh_record(self, asset_id):
        assert threading.get_ident() == self.owner
        return super().refresh_record(asset_id)

    def fetch(self, url):
        self.calls.append((url, threading.get_ident()))
        try:
            if self.barrier and url.rsplit('/', 1)[-1] in ('A', 'B', 'C', 'D'):
                self.barrier.wait(timeout=5)
                # Force a different stream completion order on four lanes.
                time.sleep((ord('D') - ord(url[-1])) * 0.02)
            for chunk in super().fetch(url):
                yield chunk
                if self.stop is not None:
                    self.stop.set()
                    time.sleep(0.01)
        finally:
            self.closed.append(url)


def records(ids=('A', 'B', 'C', 'D', 'E', 'F'), *, complements=True):
    pairs, payloads = [], {}
    for asset_id in ids:
        url = f'https://example.invalid/{asset_id}'
        payloads[url] = b'same-original' if asset_id in ('A', 'C') else asset_id.encode() * 12
        payloads[url + '-mov'] = b'complement-' + asset_id.encode()
        pairs.append(make_record_pair(
            asset_id, filename=f'{asset_id}.HEIC', asset_date=in_april(),
            url=url, byte_size=len(payloads[url]), with_video_complement=complements,
            complement_url=url + '-mov', complement_size=len(payloads[url + '-mov']),
        ))
    return pairs, payloads


def exercise(root, source, workers, *, sink=None, name=staging_name):
    sink = sink or OwnerSink()
    adapter = ICloudAdapter(AccountRef('test', 'test@example.invalid', root / 'session'), sink)
    outcomes = []
    with Catalog(root / 'catalog.sqlite') as catalog:
        with DownloadPool(adapter, source, catalog, workers) as pool:
            enumeration = adapter.enumerate_period(
                source, APRIL,
                on_selected=lambda obs: pool.submit(obs, root / 'staging' / name(obs), outcomes.append),
                on_observed=lambda obs: pool.pump(),
            )
        rows = catalog.conn.execute('SELECT account, asset_id, role, dest_path AS path, sha256 FROM files').fetchall()
        assert catalog.conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    files = {p.relative_to(root / 'staging').as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in (root / 'staging').glob('*')}
    for row in rows:
        assert Path(row['path']).is_file()
        assert hashlib.sha256(Path(row['path']).read_bytes()).hexdigest() == row['sha256']
    assert not list((root / 'staging').glob('*.partial*'))
    return files, outcomes, rows, enumeration, sink


def test_four_workers_conserve_serial_files_hashes_and_live_photo_affinity(tmp_path, monkeypatch):
    pairs, payloads = records()
    serial = ExercisedSource(pairs, payloads=payloads)
    parallel = ExercisedSource(pairs, payloads=payloads, workers=4)
    owner = threading.get_ident()
    replace = Path.replace
    def checked_replace(path, target):
        assert threading.get_ident() == owner
        return replace(path, target)
    monkeypatch.setattr(Path, 'replace', checked_replace)
    one = exercise(tmp_path / 'one', serial, 1)
    four = exercise(tmp_path / 'four', parallel, 4)
    assert one[0] == four[0]
    assert len(four[0]) == 12
    assert all(out.ok and out.complement_ok for out in four[1])
    assert len({thread for url, thread in parallel.calls}) == 4
    assert owner not in {thread for url, thread in parallel.calls}
    assert {thread for url, thread in serial.calls} == {owner}
    assert parallel.closed[0].endswith('/D')
    for url, thread in parallel.calls:
        if url.endswith('-mov'):
            still = (url.removesuffix('-mov'), thread)
            assert still in parallel.calls
            assert parallel.calls.index(still) < parallel.calls.index((url, thread))
    # Repetition is a verified skip, not another physical copy or catalog row.
    repeated = exercise(tmp_path / 'four', FakeSource(pairs, payloads=payloads), 4)
    assert repeated[0] == four[0]
    assert len(repeated[2]) == 12
    assert all(out.reason is Reason.ALREADY_RECORDED for out in repeated[1])


def test_name_collision_reservations_match_serial_and_preserve_unknown_file(tmp_path):
    pairs, payloads = records(complements=True)
    name = lambda obs: 'same.HEIC'
    one = exercise(tmp_path / 'one', FakeSource(pairs, payloads=payloads), 1, name=name)
    four = exercise(tmp_path / 'four', FakeSource(pairs, payloads=payloads), 4, name=name)
    assert one[0] == four[0]
    assert len(four[0]) == 12
    root = tmp_path / 'foreign'
    (root / 'staging').mkdir(parents=True)
    (root / 'staging' / 'same.HEIC').write_bytes(b'untouched')
    result = exercise(root, FakeSource(pairs, payloads=payloads), 4, name=name)
    assert (root / 'staging' / 'same.HEIC').read_bytes() == b'untouched'
    assert all(o.reason is Reason.DESTINATION_COLLISION for o in result[1])


def test_cancel_mid_transfer_closes_streams_and_leaves_no_catalog_claim(tmp_path):
    pairs, payloads = records(complements=False)
    stop = threading.Event()
    source = ExercisedSource(pairs, payloads=payloads, workers=4, stop=stop)
    with stopping_with(stop):
        files, outcomes, rows, enumeration, sink = exercise(tmp_path, source, 4)
    assert not files and not rows
    assert source.calls
    assert sorted(source.closed) == sorted(url for url, thread in source.calls)
    assert outcomes
    assert all(out.reason is Reason.CANCELLED for out in outcomes)
    assert not sink.of('asset.failed')
    assert sink.of('asset.cancelled')
    assert not enumeration.complete


@pytest.mark.parametrize('workers', [1, 2])
def test_foreign_file_appearing_mid_transfer_is_a_collision_with_no_catalog_row(tmp_path, workers):
    pairs, payloads = records(ids=('A', 'B'), complements=False)
    foreign = tmp_path / 'staging' / 'A.HEIC'

    class RacingSource(FakeSource):
        def fetch(self, url):
            if url.endswith('/A'):
                foreign.write_bytes(b'someone else')
            yield from super().fetch(url)

    (tmp_path / 'staging').mkdir()
    files, outcomes, rows, enumeration, sink = exercise(
        tmp_path, RacingSource(pairs, payloads=payloads), workers,
        name=lambda obs: f'{obs.asset_id}.HEIC',
    )
    assert foreign.read_bytes() == b'someone else'
    by_asset = {out.asset_id: out for out in outcomes}
    assert by_asset['A'].reason is Reason.DESTINATION_COLLISION
    assert by_asset['B'].reason is Reason.SELECTED
    assert [row['asset_id'] for row in rows] == ['B']


def test_failed_worker_cannot_claim_bytes_or_damage_other_transactions(tmp_path):
    pairs, payloads = records(complements=False)
    class FailingSource(ExercisedSource):
        def fetch(self, url):
            if url.endswith('/B'):
                yield b'partial'
                raise ConnectionError('SECRET error body')
            yield from super().fetch(url)
    result = exercise(tmp_path, FailingSource(pairs, payloads=payloads), 4)
    assert len(result[0]) == 5
    assert {r['asset_id'] for r in result[2]} == {'A', 'C', 'D', 'E', 'F'}
    assert {o.asset_id for o in result[1] if not o.ok} == {'B'}
    assert 'SECRET' not in repr(result[4].events)


def test_simultaneous_expiry_refreshes_once_on_owner_and_uses_fresh_complement(tmp_path):
    pairs, payloads = records(complements=True)
    refreshed, fresh_payloads = records(complements=True)
    fresh_records = {}
    for pair in refreshed:
        asset_id = pair[0]['recordName']
        for field in ('resOriginalRes', 'resOriginalVidComplRes'):
            value = pair[0]['fields'][field]['value']
            old = value['downloadURL']
            value['downloadURL'] = old + '-fresh'
            payloads[old + '-fresh'] = fresh_payloads[old]
        fresh_records[asset_id] = pair
    source = ExercisedSource(
        pairs, payloads=payloads, fetch_failure=ValueError('secret URL'),
        fetch_failure_http_status=410,
        fetch_failure_urls=[f'https://example.invalid/{x}' for x in 'ABCDEF'],
        refresh_records=fresh_records,
    )
    result = exercise(tmp_path, source, 4)
    assert len(result[0]) == 12
    assert sorted(source.refresh_calls) == list('ABCDEF')
    assert all(o.ok and o.link_refreshed and o.complement_ok for o in result[1])
    assert len(result[4].of('transfer.retry')) == 6
    assert all(f['retry_cause'] == str(Reason.PROVIDER_LINK_EXPIRED)
               for f in result[4].of('transfer.retry'))


def test_bounded_submission_stops_enumerator_at_four_transfers(tmp_path):
    pairs, payloads = records(complements=False)
    release = threading.Event()
    reached = []
    class BoundedSource(ExercisedSource):
        def iter_records(self):
            for pair in super().iter_records():
                reached.append(pair[0]['recordName'])
                yield pair
        def fetch(self, url):
            if url.endswith('/A'):
                # The fifth record can be projected before submit backpressure,
                # but a sixth cannot be selected until a lane becomes free.
                time.sleep(0.05)
                assert len(reached) <= 5
                release.set()
            assert release.wait(5)
            yield from super().fetch(url)
    result = exercise(tmp_path, BoundedSource(pairs, payloads=payloads), 4)
    assert len(result[0]) == 6


def test_owner_exception_joins_and_cleans_active_partials(tmp_path):
    pairs, payloads = records(complements=False)
    source = ExercisedSource(pairs, payloads=payloads)
    adapter = ICloudAdapter(AccountRef('test', 'test@example.invalid', tmp_path), OwnerSink())
    with Catalog(tmp_path / 'catalog.sqlite') as catalog:
        with pytest.raises(KeyboardInterrupt):
            with DownloadPool(adapter, source, catalog, 4) as pool:
                pool.submit(project_asset(*pairs[0]), tmp_path / 'A.HEIC', lambda o: None)
                raise KeyboardInterrupt()
        assert not list(tmp_path.glob('*.partial*'))
        assert catalog.conn.execute('SELECT count(*) FROM files').fetchone()[0] == 0
    assert sorted(source.closed) == sorted(url for url, thread in source.calls)


def test_progress_and_stage_timings_are_owner_emitted_and_redacted(tmp_path, monkeypatch):
    monkeypatch.setattr('photoflow.icloud.transfers._PROGRESS_INTERVAL_NS', 0)
    pairs, payloads = records(complements=True)
    result = exercise(tmp_path, FakeSource(pairs, payloads=payloads), 4)
    sink = result[4]
    assert sink.of('transfer.progress')
    for fields in sink.of('transfer.progress'):
        assert fields['downloaded_bytes'] > 0
        assert fields['elapsed_ms'] >= 0
    for fields in sink.of('asset.downloaded') + sink.of('complement.downloaded'):
        for key in ('get_headers_ms', 'get_first_byte_ms', 'stream_end_ms', 'write_hash_ms', 'catalog_ms', 'rename_ms'):
            assert isinstance(fields[key], (int, float))
            assert fields[key] >= 0
        assert fields['write_hash_ms'] <= fields['stream_end_ms']
    assert 'https://' not in repr(sink.events)


def test_streaming_selection_retains_only_pending_observations_and_limit_count(tmp_path):
    pairs, payloads = records(complements=False)
    source = FakeSource(pairs, payloads=payloads)
    sink = OwnerSink()
    adapter = ICloudAdapter(AccountRef('test', 'test@example.invalid', tmp_path), sink)
    outcomes = []
    with Catalog(tmp_path / 'catalog.sqlite') as catalog:
        with DownloadPool(adapter, source, catalog, 4) as pool:
            result = adapter.enumerate_period(
                source, APRIL, limit=3, retain_selected=False,
                on_selected=lambda obs: pool.submit(obs, tmp_path / staging_name(obs), outcomes.append),
            )
    assert result.selected == []
    assert result.selected_count == 3
    assert result.observed == 6
    assert len(outcomes) == 3
    assert sink.only('enumeration.coverage')['selected'] == 3
    assert not adapter._url_minted_ns


def test_foreign_partial_created_after_reservation_is_not_deleted(tmp_path):
    pairs, payloads = records(ids=('A',), complements=False)
    source = FakeSource(pairs, payloads=payloads)
    adapter = ICloudAdapter(AccountRef('test', 'test@example.invalid', tmp_path), OwnerSink())
    from photoflow.icloud.transfers import stream_transfer
    with Catalog(tmp_path / 'catalog.sqlite') as catalog:
        steps = adapter.download_steps(source, project_asset(*pairs[0]), tmp_path / 'A.HEIC', catalog)
        request = next(steps)
        request.partial.write_bytes(b'foreign-partial')
        result = stream_transfer(request, source)
        with pytest.raises(StopIteration) as completed:
            steps.send(result)
        assert not completed.value.value.ok
        assert request.partial.read_bytes() == b'foreign-partial'
        assert catalog.conn.execute('SELECT count(*) FROM files').fetchone()[0] == 0


def test_reserved_destination_sends_the_second_asset_to_its_distinct_name_without_writing_to_it(tmp_path):
    from photoflow.icloud.adapter import _distinct_destination
    from photoflow.icloud.transfers import stream_transfer
    pairs, payloads = records(ids=('A',), complements=False)
    source = FakeSource(pairs, payloads=payloads)
    observation = project_asset(*pairs[0])
    adapter = ICloudAdapter(AccountRef('test', 'test@example.invalid', tmp_path), OwnerSink())
    shared = tmp_path / 'same.HEIC'
    adapter._reserved.add(shared)
    with Catalog(tmp_path / 'catalog.sqlite') as catalog:
        steps = adapter.download_steps(source, observation, shared, catalog)
        request = next(steps)
        distinct = _distinct_destination(shared, 'test', observation)
        assert request.partial.name.startswith(distinct.name)
        assert not shared.exists() and not list(tmp_path.glob('same.HEIC*'))
        with pytest.raises(StopIteration) as completed:
            steps.send(stream_transfer(request, source))
        outcome = completed.value.value
        assert outcome.reason is Reason.SELECTED
        assert outcome.path == distinct
        assert distinct.read_bytes() == payloads['https://example.invalid/A']
        assert not shared.exists()
        assert [row['dest_path'] for row in catalog.conn.execute('SELECT dest_path FROM files')] == [distinct.as_posix()]


@pytest.mark.parametrize('workers', [1, 2])
def test_failed_rename_leaves_a_row_that_the_next_run_restages(tmp_path, monkeypatch, workers):
    pairs, payloads = records(ids=('A',), complements=False)
    name = lambda obs: 'A.HEIC'
    real_replace = Path.replace
    def failing_replace(path, target):
        raise PermissionError('locked')
    monkeypatch.setattr(Path, 'replace', failing_replace)
    (tmp_path / 'staging').mkdir()
    adapter = ICloudAdapter(AccountRef('test', 'test@example.invalid', tmp_path / 'session'), OwnerSink())
    with Catalog(tmp_path / 'catalog.sqlite') as catalog:
        with pytest.raises(PermissionError):
            with DownloadPool(adapter, FakeSource(pairs, payloads=payloads), catalog, workers) as pool:
                pool.submit(project_asset(*pairs[0]), tmp_path / 'staging' / 'A.HEIC', lambda outcome: None)
        assert catalog.conn.execute('SELECT COUNT(*) FROM files').fetchone()[0] == 1
    monkeypatch.setattr(Path, 'replace', real_replace)
    assert not (tmp_path / 'staging' / 'A.HEIC').exists()
    for leftover in (tmp_path / 'staging').glob('*.partial*'):
        leftover.unlink()
    files, outcomes, rows, enumeration, sink = exercise(
        tmp_path, FakeSource(pairs, payloads=payloads), workers, name=name,
    )
    assert [o.reason for o in outcomes] == [Reason.SELECTED]
    assert (tmp_path / 'staging' / 'A.HEIC').read_bytes() == payloads['https://example.invalid/A']
    assert len(rows) == 1


@pytest.mark.parametrize('workers', [1, 2])
def test_kill_between_write_and_commit_leaves_no_destination_and_no_row(tmp_path, workers):
    pairs, payloads = records(ids=('A',), complements=False)
    (tmp_path / 'staging').mkdir()
    adapter = ICloudAdapter(AccountRef('test', 'test@example.invalid', tmp_path / 'session'), OwnerSink())
    with Catalog(tmp_path / 'catalog.sqlite') as catalog:
        def killed(**kwargs):
            raise KeyboardInterrupt
        catalog.record = killed
        with pytest.raises(KeyboardInterrupt):
            with DownloadPool(adapter, FakeSource(pairs, payloads=payloads), catalog, workers) as pool:
                pool.submit(project_asset(*pairs[0]), tmp_path / 'staging' / 'A.HEIC', lambda outcome: None)
        assert catalog.conn.execute('SELECT COUNT(*) FROM files').fetchone()[0] == 0
    assert not (tmp_path / 'staging' / 'A.HEIC').exists()
