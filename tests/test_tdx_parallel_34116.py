"""3.4.1.16：tdx导入按证券并发（多个取数进程），同一证券始终由同一线程处理。"""
import threading
from unittest.mock import Mock

from duckdb_storage.tdx_service import download
from tests.test_tdx_cli import PROFILE, options, raw


def _parallel_factory(record_threads):
    made = []

    def factory(*_args, **_kwargs):
        client = Mock(environment={"profile": PROFILE}, quarantined=False)

        def fetch(stock, period, *a, **k):
            record_threads.setdefault(stock, set()).add(threading.get_ident())
            return {"records": raw(period)}

        client.fetch.side_effect = fetch
        made.append(client)
        return client

    factory.supports_parallel = True
    factory.made = made
    return factory


STOCKS = ["600309.SH", "600000.SH", "000001.SZ", "601318.SH", "600519.SH", "000002.SZ"]


def test_parallel_download_writes_every_stock_once_per_thread(tmp_path, tmp_settings):
    threads = {}
    factory = _parallel_factory(threads)
    result = download(options(tmp_path, stocks=STOCKS, periods=["1d", "5m"], workers=4),
                      client_factory=factory)
    assert result["ok"], result
    assert result["workers_effective"] == 4
    assert len(factory.made) == 4
    done = {(t["stock"], t["period"]) for t in result["tasks"] if t["status"] == "completed"}
    assert done == {(s, p) for s in STOCKS for p in ("1d", "5m")}
    # 同一证券的各周期都在同一线程里（不会两个线程同时写一只证券的库）
    assert all(len(ids) == 1 for ids in threads.values())
    for client in factory.made:
        client.close.assert_called()


def test_parallel_matches_serial_counts(tmp_path, tmp_settings):
    serial = download(options(tmp_path / "a", stocks=STOCKS, workers=1),
                      client_factory=_parallel_factory({}))
    parallel = download(options(tmp_path / "b", stocks=STOCKS, workers=3),
                        client_factory=_parallel_factory({}))
    assert serial["workers_effective"] == 1 and parallel["workers_effective"] == 3
    for key in ("written", "unchanged", "skipped", "failed", "ok"):
        assert serial[key] == parallel[key]


def test_parallel_cancel_stops_all_workers(tmp_path, tmp_settings):
    calls = []
    stop = threading.Event()
    factory = _parallel_factory({})
    original = factory

    def cancelling_factory(*a, **k):
        client = original(*a, **k)
        inner = client.fetch.side_effect

        def fetch(stock, period, *args, **kwargs):
            calls.append(stock)
            if len(calls) >= 2:
                stop.set()
            return inner(stock, period, *args, **kwargs)

        client.fetch.side_effect = fetch
        return client

    cancelling_factory.supports_parallel = True
    result = download(options(tmp_path, stocks=STOCKS * 1, workers=2), client_factory=cancelling_factory,
                      cancelled=stop.is_set)
    assert result["status"] == "cancelled"
    assert len(calls) < len(STOCKS)


def test_untagged_factory_stays_serial(tmp_path, tmp_settings):
    client = Mock(environment={"profile": PROFILE}, quarantined=False)
    client.fetch.return_value = {"records": raw()}
    result = download(options(tmp_path, stocks=STOCKS[:3], workers=4), client_factory=lambda *a, **k: client)
    assert result["workers_effective"] == 1 and result["ok"]
