# -*- coding: utf-8 -*-
"""日线数据层: 股票列表 + 单票日K, 三级免费源(东财→akshare→腾讯), 磁盘缓存。

零第三方行情库依赖(不依赖 tushare/akshare 亦可跑——akshare 仅作备用源, 缺失自动跳过)。
所有数据缓存到 ./cache/, 历史K线静态拉一次永久复用。
"""
import datetime
import json
import os
import random
import time

import pandas as pd
import requests

CACHE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'cache')
_BASIC = os.path.join(CACHE, 'basic.csv')

_HEADERS = {'Referer': 'https://quote.eastmoney.com/',
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)'}


def _cache_get(kind, key, max_age=None):
    p = os.path.join(CACHE, f'{kind}_{key}.json')
    if os.path.exists(p):
        if max_age is None or time.time() - os.path.getmtime(p) < max_age:
            try:
                return json.load(open(p, encoding='utf-8'))
            except Exception:
                pass
    return None


def _cache_put(kind, key, obj):
    os.makedirs(CACHE, exist_ok=True)
    p = os.path.join(CACHE, f'{kind}_{key}.json')
    t = p + '.tmp'
    json.dump(obj, open(t, 'w', encoding='utf-8'), ensure_ascii=False)
    os.replace(t, p)


# ---------------- 股票列表 ----------------

def stock_list():
    """全部在交易A股 [(code6, name)], 24h缓存; 东财clist多域名轮换+新浪兜底。"""
    hit = _cache_get('basic', 'all', max_age=24 * 3600)
    if hit:
        return hit
    out = []
    hosts = ['82.push2.eastmoney.com', '33.push2.eastmoney.com', 'push2.eastmoney.com']
    for pn in (1, 2):
        rows = []
        for host in hosts:
            try:
                j = requests.get(
                    f'https://{host}/api/qt/clist/get',
                    params={'pn': pn, 'pz': '4000', 'po': '1', 'np': '1',
                            'fltt': '2', 'invt': '2', 'fid': 'f12', 'fs': 'm:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23',
                            'fields': 'f12,f14,f13'},
                    headers=_HEADERS, timeout=12).json()
                rows = (j.get('data') or {}).get('diff') or []
                if rows:
                    break
            except Exception:
                continue
        for r in rows:
            code = str(r.get('f12', '')).zfill(6)
            mkt = r.get('f13')
            if mkt == 1 and not code.startswith('6'):
                continue
            if mkt == 0 and not code.startswith(('0', '3')):
                continue
            out.append((code, str(r.get('f14', ''))))
    if not out:
        # 新浪兜底(EM clist断供期, 11/30起): code=纯6位, symbol前缀=sh/sz/bj(北交所剔除)
        try:
            for page in range(1, 70):
                j = requests.get('https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData',
                                 params={'page': str(page), 'num': '100', 'sort': 'symbol', 'asc': '1',
                                         'node': 'hs_a', 'symbol': '', '_s_r_a': 'auto'},
                                 headers={'Referer': 'https://finance.sina.com.cn'}, timeout=20).json()
                if not j:
                    break
                out += [(str(x['code']).zfill(6), x['name']) for x in j
                        if str(x.get('symbol', '')).startswith(('sh', 'sz'))]
                if len(j) < 100:
                    break
        except Exception:
            pass
    if out:
        # 过滤 ST/退市(名称含 ST 或 退)
        out = [(c, n) for c, n in out if 'ST' not in n and '退' not in n]
        _cache_put('basic', 'all', out)
    return out


# ---------------- 单票日K ----------------

def _em_klines(code, s0, e0):
    secid = ('1.' if code[0] == '6' else '0.') + code
    j = requests.get('https://push2his.eastmoney.com/api/qt/stock/kline/get',
                     params={'secid': secid, 'klt': '101', 'fqt': '0',
                             'beg': s0, 'end': e0,
                             'fields1': 'f1,f2,f3', 'fields2': 'f51,f52,f53,f54,f55,f56',
                             'lmt': '10000'},
                     headers=_HEADERS, timeout=12).json()
    ks = ((j.get('data') or {}).get('klines')) or []
    out = []
    for line in ks:
        d, o, c, h, l, v = line.split(',')[:6]
        out.append([d.replace('-', ''), float(o), float(h), float(l), float(c), float(v)])
    return out


def _ak_klines(code, s0, e0):
    try:
        import akshare as ak
        fn = getattr(ak, 'stock_zh_a_hist_em', None) or getattr(ak, 'stock_zh_a_hist')
        df = fn(symbol=code, period='daily', start_date=s0, end_date=e0, adjust='')
        if df is None or df.empty:
            return []
        return [[str(r['日期']).replace('-', ''), float(r['开盘']), float(r['最高']),
                 float(r['最低']), float(r['收盘']), float(r['成交量'])]
                for _, r in df.iterrows()]
    except Exception:
        return []


def _tx_klines(code, s0, e0):
    sym = ('sh' if code[0] == '6' else 'sz') + code
    for url in (f'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,{320}',
                f'https://web.ifzq.gtimg.cn/appstock/app/kline/kline?param={sym},day,,,{320}'):
        try:
            j = requests.get(url, headers={'Referer': 'https://gu.qq.com'}, timeout=12).json()
            node = j.get('data', {}).get(sym, {}) or {}
            ks = node.get('qfqday') or node.get('day') or []
            out = []
            for b in ks:
                d = b[0].replace('-', '')
                if s0 <= d <= e0:
                    out.append([d, float(b[1]), float(b[3]), float(b[4]), float(b[2]), float(b[5])])
            if out:
                return out
        except Exception:
            continue
    # 新浪兜底(datalen=1500≈2020-10起, 略短于fqkline但常用)
    try:
        r = requests.get('https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData'
                         f'?symbol={sym}&scale=240&ma=no&datalen=1500',
                         headers={'Referer': 'https://finance.sina.com.cn'}, timeout=12).json()
        out = [[str(x['day']).replace('-', ''), float(x['open']), float(x['high']),
                float(x['low']), float(x['close']), float(x['volume'])]
               for x in (r if isinstance(r, list) else []) if s0 <= str(x['day']).replace('-', '') <= e0]
        return out
    except Exception:
        return []


def klines(code, s0, e0, use_cache=True):
    """[{d,o,h,l,c,v}] 不复权日线(与原项目口径一致, 除权段由调用方按跳空剔除)。"""
    key = f'{code}_{s0}_{e0}'
    if use_cache:
        hit = _cache_get('kl', key)
        if hit and hit.get('rows'):
            return pd.DataFrame(hit['rows'], columns=['d', 'o', 'h', 'l', 'c', 'v'])
    for fn in (_em_klines, _ak_klines, _tx_klines):
        try:
            rows = fn(code, s0, e0)
        except Exception:
            rows = []
        if rows:
            rows.sort(key=lambda r: r[0])
            if use_cache:
                _cache_put('kl', key, {'end': e0, 'rows': rows})
            return pd.DataFrame(rows, columns=['d', 'o', 'h', 'l', 'c', 'v'])
        time.sleep(0.2)
    return None
