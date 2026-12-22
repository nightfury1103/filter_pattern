from datetime import date, datetime, timedelta
import json
import re
from pathlib import Path

from filter_pattern import compass_publish as cp
from filter_pattern.compass_navigation import compass_panel
from filter_pattern.report import write_html_payload, write_site_index, validate_published_site
from filter_pattern.models import Candle


def candles():
    return [Candle(datetime(2023,1,1)+timedelta(days=i),100+i*.1,102+i*.1,99+i*.1,101+i*.1,1)
            for i in range(800)]


def test_latest_d1_display_completed_outcomes_only_and_no_old_data_reuse(tmp_path):
    cutoff=date(2025,1,15)
    cs=[c for c in candles() if c.datetime.date()<=cutoff]
    inputs={s:cs for s in cp.SOURCES}
    payload=cp.build_payload(inputs,cutoff,'2025-01-15T12:00:00Z')
    assert len(payload['assets'])==7
    gold=payload['assets']['XAUUSD']
    assert gold['proxy'] and gold['source_symbol']=='GC=F'
    for a in payload['assets'].values():
        assert a['last_date']=='2025-01-15'
        assert a['latest_provisional'] is True
        assert a['history'][-1]['provisional'] is True
        assert a['history'][-1]['close']==cs[-1].close
        assert not a['history'][-2]['provisional']
        assert all(o['exit_date']<'2025-01-15' for r in a['history'] for o in r['outcomes'].values())
    cp.publish(tmp_path/'compass',inputs,cutoff)
    inputs['XAUUSD']=ValueError('Provider unavailable')
    manifest=cp.publish(tmp_path/'compass',inputs,cutoff)
    saved=json.loads((tmp_path/'compass/results.json').read_text(encoding='utf-8'))
    assert manifest['available']==6 and manifest['missing']==['XAUUSD']
    assert saved['assets']['XAUUSD']['history']==[]
    assert 'Provider unavailable' not in (tmp_path/'compass/index.html').read_text(encoding='utf-8')


def test_intraday_quote_changes_current_compass_not_completed_history():
    from dataclasses import replace
    cutoff=date(2025,1,15)
    cs=[c for c in candles() if c.datetime.date()<=cutoff]
    first=cp.build_payload({'BTCUSD':cs},cutoff,'2025-01-15T12:00:00Z')['assets']['BTCUSD']['history']
    updated=cs[:-1]+[replace(cs[-1],close=150,low=140)]
    second=cp.build_payload({'BTCUSD':updated},cutoff,'2025-01-15T13:00:00Z')['assets']['BTCUSD']['history']
    assert first[:-1]==second[:-1]
    assert first[-1]['forecasts']!=second[-1]['forecasts']
    assert second[-1]['close']==150 and second[-1]['outcomes']=={}
    assert '10' not in second[-11]['outcomes']
    assert '10' in second[-12]['outcomes']


def test_next_day_session_label_retained_without_premature_outcome():
    cs=[c for c in candles() if c.datetime.date()<=date(2025,1,16)]
    a=cp.build_payload({'XAUUSD':cs},date(2025,1,15),'2025-01-15T23:30:00Z')['assets']['XAUUSD']
    assert a['last_date']=='2025-01-16' and a['latest_provisional']
    assert all(o['exit_date']<'2025-01-15' for r in a['history'] for o in r['outcomes'].values())


def test_all_failed_refresh_replaces_previous_page_with_status(tmp_path):
    cp.publish(tmp_path,{s:ValueError('unavailable') for s in cp.SOURCES},date(2025,1,15))
    text=(tmp_path/'index.html').read_text(encoding='utf-8')
    assert 'Chưa có dữ liệu D1 hợp lệ' in text
    assert '<script>' not in text


def test_navigation_added_after_rrg_and_relative_paths(tmp_path):
    assert compass_panel(tmp_path/'d1/index.html')==''
    cp.publish(tmp_path/'compass',{s:candles() for s in cp.SOURCES},date(2025,1,15))
    p={'timeframe':'D1','config':{'timeframe':'D1'},'candidates':[],'rejected':[]}
    source=tmp_path/'d1/results.json'; source.parent.mkdir()
    source.write_text(json.dumps(p))
    write_html_payload(p,source.with_name('index.html'))
    write_site_index([source],tmp_path/'index.html')
    child=source.with_name('index.html').read_text()
    root=(tmp_path/'index.html').read_text()
    assert 'href="../compass/index.html"' in child and 'src="../compass/index.html"' in child
    assert 'href="compass/index.html"' in root
    assert 'Market Compass — thử nghiệm' in child
    assert validate_published_site(tmp_path)['total_bytes']>0


def test_fetch_uses_existing_daily_providers_and_isolates_failure(monkeypatch):
    calls=[]
    def yahoo(symbols,**kw):
        calls.append(('yahoo',symbols,kw));return {s:[] for s in symbols}
    def vn(symbols,**kw):
        calls.append(('vn',symbols,kw));raise RuntimeError('unavailable')
    monkeypatch.setattr(cp,'load_yahoo_ohlcv_many',yahoo)
    monkeypatch.setattr(cp,'load_vnstock_ohlcv_many',vn)
    monkeypatch.setattr(cp.time, "sleep", lambda _: None)
    result=cp.fetch_sources()
    assert set(result)==set(cp.SOURCES)
    assert isinstance(result['E1VFVN30'],RuntimeError)
    assert calls[0][2]=={'period':'10y','timeframe':'D1'}
    assert 'GC=F' in calls[0][1] and 'BTC-USD' in calls[0][1]
    assert [call[2] for call in calls[1:]]==[
        {'period':'10y','timeframe':'D1','source':source}
        for source in ('VCI','VCI','VCI','DNSE')
    ]


def test_workflow_refreshes_before_combined_reports_and_validation():
    text=Path('.github/workflows/scanner-pages-v2.yml').read_text()
    step='python -m filter_pattern.compass_publish --out public/compass'
    assert text.index(step)<text.index('name: Build combined D1 report')
    assert text.index(step)<text.index('name: Build combined H4 report')
    assert text.index(step)<text.index('name: Validate Pages size')
    assert 'vnstocks.com' not in text
    assert not re.search(r"pip install[^\n]*(?:vnstock|vnai)", text, re.IGNORECASE)
    assert 'name: Install Compass Vietnam data provider' not in text


def test_vietcap_retries_before_dnse(monkeypatch):
    cs = candles()
    calls = []
    monkeypatch.setattr(cp, 'load_yahoo_ohlcv_many', lambda *args, **kwargs: {})
    monkeypatch.setattr(cp.time, 'sleep', lambda _: None)

    def vn(symbols, *, period, timeframe, source):
        calls.append(source)
        return {'E1VFVN30': cs if source == 'DNSE' else RuntimeError('unavailable')}

    monkeypatch.setattr(cp, 'load_vnstock_ohlcv_many', vn)
    assert cp.fetch_sources()['E1VFVN30'] == cs
    assert calls == ['VCI', 'VCI', 'VCI', 'DNSE']
    calls.clear()

    def recovered(symbols, *, period, timeframe, source):
        calls.append(source)
        return {'E1VFVN30': cs if len(calls) == 2 else []}

    monkeypatch.setattr(cp, 'load_vnstock_ohlcv_many', recovered)
    assert cp.fetch_sources()['E1VFVN30'] == cs
    assert calls == ['VCI', 'VCI']


def test_rejected_ohlc_preserves_sector_benchmark_closes(tmp_path):
    from dataclasses import replace
    from filter_pattern.stock_sectors import sector_rrg

    cs = candles()
    bad = [replace(cs[0], high=cs[0].low), *cs[1:]]
    cutoff = cs[-1].datetime.date()
    valid = cp.build_payload({'E1VFVN30': cs}, cutoff, 'test')
    manifest = cp.publish(tmp_path, {'E1VFVN30': bad}, cutoff)
    rejected = json.loads((tmp_path / 'results.json').read_text())
    asset = rejected['assets']['E1VFVN30']
    assert 'E1VFVN30' in manifest['missing']
    assert 'E1VFVN30' in rejected['errors']
    assert asset['history'] == [] and asset['last_date'] is None
    assert asset['benchmark_closes'] == [
        {'date': c.datetime.date().isoformat(), 'close': c.close} for c in cs[-400:]
    ]
    totals = [{'Vietnam stock': {'Financials': {
        f'{a.datetime.date()}/{b.datetime.date()}': [0.002 + i * 0.0001, 1]
        for i, (a, b) in enumerate(zip(cs[-30:], cs[-29:]))
    }}}]
    expected = sector_rrg(totals, valid)
    assert expected['Vietnam stock']['sectors']
    assert sector_rrg(totals, rejected) == expected
