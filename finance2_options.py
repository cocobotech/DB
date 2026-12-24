"""Finance2 daily snapshot · 与 Colab 年度库兼容。由 pc.py 或 cloud.py 调用。"""
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
import time, re, json, sqlite3, tempfile, shutil, os, hashlib
from contextlib import closing

import pandas as pd
import yfinance as yf
import exchange_calendars as xc

ET = ZoneInfo('America/New_York')

TICKERS = ["INTC", "QQQ", "SPY", "ANT", "AMD", "SPCX", "VIX", "TSLA", "NVDA", "MU", "MSFT", "AAPL", "GOOG"]
YAHOO_SYMBOLS = {"VIX": "^VIX"}
PAUSE = 0.85          # 相邻请求间隔（秒）
RETRIES = 2           # 单次失败后额外尝试次数
ALLOW_INTRADAY = False  # 自动化只写盘后数据
CAL = xc.get_calendar('XNYS')



def utc():
    return datetime.now(timezone.utc)

def today_et():
    return utc().astimezone(ET).date().isoformat()

def stage_for(day, at):
    if not CAL.is_session(day):
        return None
    opening = CAL.session_open(day).to_pydatetime()
    close = CAL.session_close(day).to_pydatetime()
    if at < opening or at.astimezone(ET).date().isoformat() != day:
        return None
    return 2 if at >= close + timedelta(minutes=45) else 0

def retry(call):
    for attempt in range(RETRIES + 1):
        time.sleep(PAUSE)
        try:
            return call()
        except Exception as exc:
            if attempt == RETRIES:
                raise
            limited = '429' in str(exc) or 'ratelimit' in type(exc).__name__.lower()
            wait = (30 if limited else 2) * 2**attempt
            print(f"    重试 {attempt+1}/{RETRIES}，等待 {wait}s · {str(exc)[:90]}", flush=True)
            time.sleep(wait)

def read_expiry(stock, exp, day):
    chain = stock.option_chain(exp)
    quote = chain.underlying or {}
    ts = quote.get('regularMarketTime')
    if not ts or datetime.fromtimestamp(int(ts), ET).date().isoformat() != day:
        raise ValueError("标的 regularMarketTime 缺失或非当天")
    if today_et() != day:
        raise ValueError('采集中已跨越美东午夜')
    rows, seen = [], set()
    for cp, frame in (('C', chain.calls), ('P', chain.puts)):
        if frame is None or frame.empty:
            raise ValueError(f"{exp} 缺少 {cp} 链")
        # 标准化时间、NaN 和 numpy 标量，缺失成交量、持仓量绝不补零。
        for r in json.loads(frame.to_json(orient='records', date_format='iso', double_precision=15)):
            occ = r.get('contractSymbol') or ''
            if (len(occ) <= 15 or occ[-15:-8] != exp[2:].replace('-', '') + cp
                    or not occ[-8:].isdigit() or occ in seen or r.get('strike') is None):
                raise ValueError(f'到期日、类型、行权价缺失或合约编号重复：{occ}')
            seen.add(occ)
            for field in ('volume', 'openInterest'):
                v = r.get(field)
                if v is not None and (int(v) != v or v < 0):
                    raise ValueError(f'{field} 无效：{occ}')
            r['side'] = cp
            rows.append(r)
    return dict(rows=rows, quote=quote, fetched_utc=utc().isoformat())

def collect(ticker, day):
    symbol = YAHOO_SYMBOLS.get(ticker, ticker)
    stock = yf.Ticker(symbol)
    start = utc()
    stage = stage_for(day, start)
    if stage is None or (stage == 0 and not ALLOW_INTRADAY):
        raise RuntimeError("不是当日可采集时间")
    def list_expiries():
        dates = sorted(set(d for d in stock.options if d >= day))
        if not dates:
            raise ValueError(f'{symbol} 没有可用到期日')
        return dates
    exps = retry(list_expiries)
    print(f'  {ticker} ← {symbol}，共 {len(exps)} 个到期日', flush=True)
    result = dict(ticker=ticker, symbol=symbol, day=day, started_utc=start.isoformat(),
                  stage=stage, expected=exps, chains={}, errors={})
    for i, exp in enumerate(exps, 1):
        if today_et() != day:
            result['errors'][exp] = '已跨美东午夜，停止此标的'
            break
        try:
            data = retry(lambda: read_expiry(stock, exp, day))
            result['chains'][exp] = data
            print(f"    {i:02}/{len(exps)}  {exp}  {len(data['rows']):,} 份", flush=True)
        except Exception as exc:
            result['errors'][exp] = f"{type(exc).__name__}: {str(exc)[:160]}"
            print(f"    ⚠️ {exp} {result['errors'][exp]}", flush=True)
            if 'ratelimit' in type(exc).__name__.lower() or '429' in str(exc):
                break
    if not result['chains']:
        raise RuntimeError(f"未获得有效期权链：{str(result['errors'])[:260]}")
    return result


SCHEMA = """
CREATE TABLE IF NOT EXISTS vday(
    tk TEXT, d TEXT, spot REAL, stage INTEGER, taken TEXT, src TEXT,
    yahoo_symbol TEXT, expected INTEGER, received INTEGER, row_count INTEGER,
    prev_session TEXT, errors TEXT, source_version TEXT,
    PRIMARY KEY(tk,d)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS oday(
    tk TEXT, d TEXT, exps TEXT, total INTEGER, taken TEXT, quality TEXT,
    PRIMARY KEY(tk,d)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS vol(
    tk TEXT, d TEXT, occ TEXT, exp TEXT NOT NULL, strike REAL NOT NULL,
    cp TEXT CHECK(cp IN ('C','P')), v INTEGER, last REAL, bid REAL, ask REAL,
    change REAL, percent_change REAL, iv REAL, itm INTEGER,
    contract_size TEXT, currency TEXT, last_trade_utc TEXT,
    volume_raw INTEGER, volume_flag TEXT, PRIMARY KEY(tk,d,occ)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS oi(
    tk TEXT, d TEXT, occ TEXT, oi INTEGER, raw_oi INTEGER,
    PRIMARY KEY(tk,d,occ)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS chains(
    tk TEXT, d TEXT, exp TEXT, collected_utc TEXT, call_count INTEGER,
    put_count INTEGER, quote_json TEXT, oi_flag TEXT,
    PRIMARY KEY(tk,d,exp)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS by_contract ON vol(occ,d);
CREATE VIEW IF NOT EXISTS options AS
    SELECT v.d AS trade_date, v.tk AS ticker, v.occ AS contractSymbol,
           v.exp AS expiry, v.strike, v.cp AS side, v.v AS volume,
           i.oi AS openInterest, v.last AS lastPrice, v.bid, v.ask,
           v.change, v.percent_change AS percentChange, v.iv AS impliedVolatility,
           v.itm AS inTheMoney, v.contract_size AS contractSize, v.currency,
           v.last_trade_utc AS lastTradeDate, s.spot AS underlying_price,
           v.volume_raw, v.volume_flag, i.raw_oi, c.oi_flag,
           c.collected_utc, s.stage, s.yahoo_symbol
    FROM vol v JOIN oi i USING(tk,d,occ) JOIN vday s USING(tk,d)
               JOIN chains c USING(tk,d,exp);
"""
APP_ID = 0x46324F50
SCHEMA_VERSION = 1

def flatten(s):
    """保留原始数据。成交时间不是采集日时，正成交量只保留在原始列。"""
    key = (s['ticker'], s['day'])
    vols, ois, detail = [], [], []
    for exp, item in s['chains'].items():
        rows = item['rows']
        calls = sum(r['side'] == 'C' for r in rows)
        all_empty = not any((r['openInterest'] or 0) > 0 for r in rows)
        flag = 'unverified_all_zero_or_null' if all_empty else 'as_reported'
        detail.append((*key, exp, item['fetched_utc'], calls, len(rows)-calls,
                       json.dumps(item['quote'], ensure_ascii=False, default=str), flag))
        for r in rows:
            occ, td = r['contractSymbol'], r.get('lastTradeDate')
            try:
                td_et = datetime.fromisoformat(td.replace('Z','+00:00')).astimezone(ET).date().isoformat()
            except (AttributeError, ValueError, TypeError):
                td_et = None
            v = raw = r.get('volume')
            note = 'missing' if raw is None else 'as_reported'
            if raw and td_et != s['day']:
                note, v = 'last_trade_not_today' if td_et else 'last_trade_unknown', None
            vols.append((*key, occ, exp, r['strike'], r['side'], v, r.get('lastPrice'),
                         r.get('bid'), r.get('ask'), r.get('change'), r.get('percentChange'),
                         r.get('impliedVolatility'), r.get('inTheMoney'), r.get('contractSize'),
                         r.get('currency'), td, raw, note))
            oi = r.get('openInterest')
            ois.append((*key, occ, None if all_empty else oi, oi))
    return vols, ois, detail

def check_db(con):
    if con.execute('PRAGMA quick_check').fetchone() != ('ok',):
        raise ValueError('SQLite 校验失败，保留原文件')

def put_day(con, s, is_new):
    """整日事务。同一天更新时不把不同时间的行情混成一份。"""
    con.execute('PRAGMA trusted_schema=OFF')
    if is_new:
        con.execute(f'PRAGMA application_id={APP_ID}')
        con.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
        con.executescript(SCHEMA)
    elif (con.execute('PRAGMA application_id').fetchone()[0] != APP_ID or
          con.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION):
        raise ValueError('同名文件不是此程序的年度库，已保留原文件')
    key = s['ticker'], s['day']
    if con.execute('SELECT 1 FROM vday WHERE tk<>? OR substr(d,1,4)<>? LIMIT 1',
                   (key[0], key[1][:4])).fetchone():
        raise ValueError('年度库中的股票代码或年份不符')
    vols, ois, detail = flatten(s)
    if not vols:
        raise ValueError('没有有效记录，跳过写入')
    old = con.execute('SELECT stage,taken,expected,received FROM vday WHERE tk=? AND d=?',key).fetchone()
    n, got = len(s['expected']), len(detail)
    if old:
        stage, taken, old_n, old_got = old
        if stage > s['stage'] or taken >= s['started_utc']:
            return '保留较新快照'
        if old_got == old_n and got < n:
            return '保留原完整快照'
        ids = {r[2] for r in vols}
        if not all(x[0] in ids for x in con.execute('SELECT occ FROM vol WHERE tk=? AND d=?', key)):
            return '新快照缺少原合约，保留原记录'
        old_oi = con.execute('SELECT COUNT(oi) FROM oi WHERE tk=? AND d=?',key).fetchone()[0]
        if sum(r[3] is not None for r in ois) < old_oi:
            return 'OI 覆盖减少，保留原记录'
        old_valid_volume = con.execute('SELECT COUNT(v) FROM vol WHERE tk=? AND d=?', key).fetchone()[0]
        if sum(r[6] is not None for r in vols) < old_valid_volume:
            return '有效成交量覆盖减少，保留原记录'
    spot = next((item['quote'].get('regularMarketPrice') for item in reversed(list(s['chains'].values()))
                 if item['quote'].get('regularMarketPrice') is not None), None)
    observed = [r[3] for r in ois if r[3] is not None]
    with con:
        if old:
            for table in ['vol','oi','chains','vday','oday']:
                con.execute(f'DELETE FROM {table} WHERE tk=? AND d=?',key)
        con.execute('INSERT INTO vday VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (*key, spot, s['stage'], s['started_utc'], 'Yahoo Finance', s['symbol'],
                     n, got, len(vols), CAL.previous_session(key[1]).date().isoformat(),
                     json.dumps(s['errors'],ensure_ascii=False), yf.__version__))
        con.execute('INSERT INTO oday VALUES (?,?,?,?,?,?)',
                    (*key, json.dumps(sorted(s['chains'])), sum(observed) if observed else None,
                     s['started_utc'], 'as_of_unverified'))
        con.executemany('INSERT INTO vol VALUES ('+','.join('?'*19)+')',vols)
        con.executemany('INSERT INTO oi VALUES (?,?,?,?,?)',ois)
        con.executemany('INSERT INTO chains VALUES (?,?,?,?,?,?,?,?)',detail)
        ct = con.execute('SELECT count(*) FROM options WHERE ticker=? AND trade_date=?',key).fetchone()[0]
        if ct != len(vols):
            raise ValueError('合约数与数据库记录数不符')
    check_db(con)
    return ('更新' if old else '新增') + (' · 部分到期日' if got<n else '')

def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda:f.read(4*1024*1024), b''):
            h.update(block)
    return h.digest()

def report(con, ticker, day):
    d = con.execute('''SELECT received,expected,stage FROM vday WHERE tk=? AND d=?''',
                    (ticker,day)).fetchone()
    stats = con.execute('''SELECT SUM(cp='C'),SUM(cp='P'),COUNT(*),
          SUM(volume_raw IS NULL),SUM(volume_flag LIKE 'last_trade_%')
          FROM vol WHERE tk=? AND d=?''',(ticker,day)).fetchone()
    missing = con.execute('SELECT COUNT(*)-COUNT(oi) FROM oi WHERE tk=? AND d=?',
                          (ticker,day)).fetchone()[0]
    return dict(标的=ticker,日期=day,阶段='盘后' if d[2]==2 else '预览',
                到期日=f'{d[0]}/{d[1]}',Call=stats[0],Put=stats[1],合约数=stats[2],
                原始量缺失=stats[3],时间待核=stats[4],OI不可用=missing)

def save_snapshot(s, db_root):
    """SQLite 始终在本地临时目录中读写，关闭并校验后再同步到 Drive。"""
    ticker, day = s['ticker'], s['day']
    if not re.fullmatch(r'[A-Z][A-Z0-9.-]{0,15}',ticker):
        raise ValueError('股票代码不能作为文件名')
    folder = Path(db_root) / day[:4]
    folder.mkdir(parents=True,exist_ok=True)
    dest = folder / (ticker+'.db')
    def fingerprint():
        if any(Path(str(dest)+ext).exists() for ext in ['-wal','-shm','-journal']):
            raise RuntimeError('数据库可能正在写入，请在其他程序关闭后重试')
        if not dest.exists():
            return None
        st = dest.stat()
        return st.st_size, st.st_mtime_ns
    original = fingerprint()
    with tempfile.TemporaryDirectory() as temp:
        local = Path(temp) / dest.name
        if original is not None:
            shutil.copyfile(dest,local)
            if local.stat().st_size != original[0] or original[0] == 0:
                raise IOError('源数据库为空或复制不完整')
        with closing(sqlite3.connect(local)) as con:
            action = put_day(con,s,original is None)
            result = report(con,ticker,day)
        if action.startswith(('新增','更新')):
            staged = folder / f'.{ticker}.{os.urandom(8).hex()}.tmp'
            try:
                shutil.copyfile(local,staged)
                if digest(staged) != digest(local):
                    raise IOError('临时文件校验失败')
                if fingerprint() != original:
                    raise RuntimeError('保存期间原库有变化，本次不覆盖')
                os.replace(staged,dest)
            finally:
                staged.unlink(missing_ok=True)
        return dict(**result,状态=action,库大小MB=round(dest.stat().st_size/1048576,2))




def scheduled_day():
    """No catch-up with a subsequent session's quote."""
    now = utc()
    day = now.astimezone(ET).date().isoformat()
    if stage_for(day, now) != 2:
        print(f'{day} 美东休市、未开盘或尚未过收盘后 45 分钟，跳过。')
        return None
    return day

def verify_existing(path, ticker, year):
    if not path.exists() or path.stat().st_size < 100:
        raise RuntimeError('缺少有效的数据库，未写入')
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as con:
        con.execute('PRAGMA trusted_schema=OFF')
        if (con.execute('PRAGMA application_id').fetchone()[0] != APP_ID or
                con.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION):
            raise ValueError('非 Finance2 年度数据库')
        check_db(con)
        if con.execute('SELECT 1 FROM vday WHERE tk<>? OR substr(d,1,4)<>? LIMIT 1',
                       (ticker, str(year))).fetchone():
            raise ValueError('标的或年份不匹配')
        con.execute('SELECT contractSymbol, volume_raw, openInterest FROM options LIMIT 1').fetchone()

def get_complete(ticker, day):
    s = collect(ticker, day)
    if (s['stage'] != 2 or s['day'] != day or s['ticker'] != ticker or
            s['errors'] or not s['expected'] or set(s['chains']) != set(s['expected'])):
        raise RuntimeError('未能获得完整盘后快照，未写入该标的。请在美东当日重试')
    return s

def save_complete(snapshot, dbroot):
    res = save_snapshot(snapshot, dbroot)
    print(f"{res['标的']} {res['日期']} {res['阶段']} {res['状态']}  "
          f"{res['合约数']:,} 份 | 到期日 {res['到期日']} | OI 不可用 {res['OI不可用']}",flush=True)
    if res['阶段'] != '盘后' or len(set(res['到期日'].split('/'))) != 1:
        raise RuntimeError('原数据仍是预览或不完整，未覆盖。请核查')
    return res['状态'].startswith(('新增','更新'))

def tickers():
    names = list(dict.fromkeys(str(t).strip().upper() for t in TICKERS))
    if not names or any(not re.fullmatch(r'[A-Z][A-Z0-9.-]{0,15}',t) for t in names):
        raise ValueError('请检查 TICKERS 中的代码')
    return names
