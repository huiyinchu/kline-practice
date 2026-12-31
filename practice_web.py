#!/usr/bin/env python3
"""双盲K线交易练习(复刻淘股吧"股票练习生"基础玩法) — Mac本地服务.

玩法: 随机抽一只A股+随机历史起点, 展示前60根日K(隐去名称/代码/日期), 玩家逐根
推进K线做 买/卖/空仓 决策; 12/11改尾盘成交——看完当天K线即按当根收盘价买卖
(尾盘决策尾盘成交, T+1: 今买次日尾盘可卖; 收盘封死涨停买不进/跌停卖不出);
可操作30根后揭晓真实标的/日期/延续走势 + 操盘评估(收益率/买入持有基准/超额/最大回撤/每笔盈亏).

运行: /usr/local/opt/python@3.11/bin/python3.11 practice_web.py  (端口5002, 复盘5001不冲突)
"""
import datetime
import json
import os
import random
import shutil
import threading

import pandas as pd
from flask import Flask, jsonify, make_response, render_template, request

from kline_practice import data

app = Flask(__name__)
LOCK = threading.Lock()
SESSIONS = {}   # 会话按用户隔离(12/08账号系统): {user: state}                       # 单人本地会话
CASH0 = 1_000_000.0
CTX, PLAY, TAIL = 60, 30, 15 # 预放K线 / 可操作根数 / 揭晓后续走势根数
PLAYERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'practice_players.json')


def _player():
    return request.headers.get('X-Player', 'local')   # 服务器经nginx注入登录用户; Mac本地local


def _players():
    try:
        return json.load(open(PLAYERS_FILE, encoding='utf-8'))
    except Exception:
        return {}


def _save_players(p):
    import shutil
    t = PLAYERS_FILE + '.tmp'
    json.dump(p, open(t, 'w', encoding='utf-8'), ensure_ascii=False)
    shutil.copyfile(t, PLAYERS_FILE)   # 服务器bind挂载文件不能rename(EBUSY)
    os.remove(t)


def _capital(user):
    return _players().get(user, {}).get('capital', CASH0)


def _settle_capital(user, eq):
    p = _players()
    p[user] = {'capital': round(eq, 2),
               'updated': datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}
    _save_players(p)


def _limit_rate(code):
    """涨跌停幅度: 创业板(30)/科创板(68) 20%, 其余主板 10%。"""
    return 0.20 if code[:2] in ('30', '68') else 0.10


def _load_universe():
    return [(c, n) for c, n in data.stock_list() if c.startswith(('60', '00', '30', '68'))]


def _klines_cached(code, s0, e0):
    """练习用K线磁盘缓存(历史K线静态, 拉一次永久复用)。返回 DataFrame 或 None。"""
    try:
        df = data.klines(code, s0, e0)
    except Exception:
        return None
    if df is not None and len(df) and not df[['o', 'c']].isna().any().any():
        df = df.rename(columns={'d': 'trade_date', 'o': 'open', 'h': 'high',
                                'l': 'low', 'c': 'close', 'v': 'vol'})
    return df


def _new_session(cash=CASH0):
    """随机票+随机起点(双盲)。返回内部会话 dict 或 None(8次抽取全失败)。
    12/11: 窗口拉大到2020-09起(创业板20%制度口径下限, 再深规则就错); 随机性加强=
    月份桶轮转(连续局不扎堆同段行情)+个股近12局去重, 历史记 practice_players.json
    的 _recent_games; 段内开盘跳空超涨跌停幅+2%的候选直接弃(除权断崖/坏数据)。"""
    uni = _load_universe()
    s0 = '20200901'
    e0 = (datetime.date.today() - datetime.timedelta(days=7)).strftime('%Y%m%d')
    hist = _players().get('_recent_games') or []
    recent_codes = {h.get('code') for h in hist}
    recent_buckets = {h.get('bucket') for h in hist}
    cands = []
    for _ in range(8):
        code, name = random.choice(uni)
        try:
            df = _klines_cached(code, s0, e0)
        except Exception:
            continue
        if df is None or len(df) < CTX + PLAY + 10 or df[['open', 'close']].isna().any().any():
            continue
        df = df.reset_index(drop=True)
        hi = len(df) - PLAY - TAIL
        if hi <= CTX:
            continue
        start_i = random.randint(CTX, hi)          # start_i = 第一根可操作K线在全序列中的下标
        seg = df.iloc[start_i - CTX: start_i + PLAY + TAIL]
        prev = df['close'].shift(1).iloc[start_i - CTX: start_i + PLAY + TAIL]
        rate = _limit_rate(code)
        if prev is not None and len(prev) == len(seg) and \
                ((seg['open'] / prev - 1).abs() > rate + 0.02).any():
            continue                                # 除权断崖/坏数据段, 弃
        bars = [{'d': str(r.trade_date), 'o': round(float(r.open), 2), 'h': round(float(r.high), 2),
                 'l': round(float(r.low), 2), 'c': round(float(r.close), 2), 'v': float(r.vol)}
                for r in seg.itertuples()]
        bucket = bars[CTX]['d'][:6]                 # 首根可操作K线所在月份=月份桶
        cands.append({'ts_code': code, 'name': str(name), 'bars': bars, 'start_i': start_i,
                      'cursor': CTX - 1, 'cash': cash, 'equity0': cash, 'shares': 0,
                      'frozen': 0, 'avg_cost': 0.0, 'pending': None, 'trades': [],
                      'equity': [], 'done': False, 'reveal': False, 'filled_today': None,
                      'bucket': bucket, 'code': code})
        if code not in recent_codes and bucket not in recent_buckets:
            break                                   # 完美样本(码和桶都没玩过)立即采用
    if not cands:
        return None
    pick = next((c for c in cands if c['code'] not in recent_codes and c['bucket'] not in recent_buckets), None)
    if pick is None:
        pick = next((c for c in cands if c['bucket'] not in recent_buckets), None)
    if pick is None:
        pick = next((c for c in cands if c['code'] not in recent_codes), None)
    if pick is None:
        pick = cands[0]
    hist = ([{'code': pick['code'], 'bucket': pick['bucket']}] + hist)[:12]
    p = _players()
    p['_recent_games'] = hist
    _save_players(p)
    pick.pop('bucket', None)
    pick.pop('code', None)
    return pick


def _public(state, fill=None, ended=False):
    """会话 → 玩家可见视图(只给到 cursor 为止的K线, 双盲不含日期)。"""
    k = state['cursor'] + 1
    return {
        'bars': state['bars'][:k],
        'cursor': state['cursor'], 'ctx': CTX, 'play_until': CTX + PLAY,
        'cash': round(state['cash'], 2),
        'shares': state['shares'], 'avail': state['shares'] - state['frozen'],
        'frozen': state.get('frozen', 0),
        'avg_cost': round(state['avg_cost'], 3),
        'equity': state['equity'][-40:],
        'pending': state.get('pending'), 'fill': fill, 'ended': ended, 'done': state['done'],
        'trades': state['trades'],   # 11/22用户: 对局图也标BS点
        'last_close': state['bars'][state['cursor']]['c'],
        'equity0': round(state['equity0'], 2), 'cash0': CASH0,
    }


def _apply_fill(state, price, prev_close, side, ratio):
    """尾盘成交(12/11用户定: 看完当天K线, 看好尾盘买/走坏尾盘卖, 当根收盘价即成交;
    原"挂单次开成交"模式弃)。T+1: 今买尾盘即冻结, 次日尾盘可卖。
    收盘封死涨停买不进/封死跌停卖不出(尾盘委托市场即闭, 无人接单)。"""
    code = state['ts_code']
    lim = _limit_rate(code)
    p = price
    if side == 'buy':
        if prev_close and p >= round(prev_close * (1 + lim), 2):
            # 12/11用户定: 换手板可买——盘中曾离开涨停价=有真实换手, 尾盘按收盘价
            # 成交模拟打板; 一字板(低=高=涨停价, 全天钉死无成交)才拒单
            bar = state['bars'][state['cursor']]
            if bar['l'] >= p - 0.005:
                return {'ok': False, 'msg': f'一字涨停 {p:.2f} 全天钉死无换手, 买不进'}
        lots = int((state['cash'] * ratio) / (p * 100)) * 100
        if lots <= 0:
            return {'ok': False, 'msg': '资金不足, 未能成交'}
        cost = lots * p
        state['avg_cost'] = ((state['avg_cost'] * state['shares'] + cost)
                             / (state['shares'] + lots))
        state['shares'] += lots
        state['frozen'] += lots        # T+1: 今买不可卖
        state['cash'] -= cost
        state['trades'].append({'idx': state['cursor'], 'side': 'buy',
                                'price': p, 'shares': lots})
        return {'ok': True, 'msg': f'尾盘买入 {lots}股 @ {p:.2f}(次日尾盘可卖)',
                'price': p, 'shares': lots}
    else:
        if prev_close and p <= round(prev_close * (1 - lim), 2):
            # 12/11用户定(B): 对称简化——换手跌停(盘中曾高于跌停价=有买家)尾盘可卖;
            # 一字跌停(高=低=跌停价, 全天钉死无买家)才拒单
            bar = state['bars'][state['cursor']]
            dn = round(prev_close * (1 - lim), 2)
            if bar['h'] <= dn + 0.005:
                return {'ok': False, 'msg': f'一字跌停 {p:.2f} 全天钉死无买家, 卖不出'}
        avail = state['shares'] - state['frozen']
        lots = min(int(avail * ratio / 100) * 100, avail)
        if lots <= 0:
            return {'ok': False, 'msg': '可卖数量不足'}
        state['shares'] -= lots
        state['frozen'] = max(0, state['frozen'] - lots)
        state['cash'] += lots * p
        state['trades'].append({'idx': state['cursor'], 'side': 'sell',
                                'price': p, 'shares': lots})
        return {'ok': True, 'msg': f'尾盘卖出 {lots}股 @ {p:.2f}', 'price': p, 'shares': lots}


def _settle(state):
    """揭晓: 真实标的/日期 + 操盘评估。"""
    bars = state['bars']
    k = state['cursor'] + 1
    eq_end = state['cash'] + state['shares'] * bars[state['cursor']]['c']
    ret = eq_end / state['equity0'] - 1
    first_play_close = bars[CTX]['c']
    bench = bars[min(state['cursor'], CTX + PLAY - 1)]['c'] / first_play_close - 1
    curve = [state['equity0']] + [e[1] for e in state['equity']]
    peak, mdd = curve[0], 0.0
    for v in curve:
        peak = max(peak, v)
        mdd = max(mdd, (peak - v) / peak)
    # 每笔已平仓盈亏(近似口径): 卖出价相对最近一次买入价
    per_trade = []
    last_buy = None
    for t in state['trades']:
        if t['side'] == 'buy':
            last_buy = t
        elif t['side'] == 'sell' and last_buy:
            per_trade.append({'idx': t['idx'], 'pnl': round((t['price'] / last_buy['price'] - 1) * 100, 2),
                              'shares': t['shares']})
    alpha = ret - bench
    if alpha >= 0.05:
        grade, remark = 'S', '大幅跑赢买入持有, 盘感在线'
    elif alpha >= 0.01:
        grade, remark = 'A', '跑赢基准, 决策有效'
    elif alpha >= -0.01:
        grade, remark = 'B', '与基准持平, 再练一把'
    elif alpha >= -0.05:
        grade, remark = 'C', '跑输基准, 回看交易点'
    else:
        grade, remark = 'D', '大幅跑输, 退潮期空仓也是招'
    return {
        'ts_code': state['ts_code'], 'name': state['name'],
        'd0': bars[0]['d'], 'd1': bars[state['cursor']]['d'],
        'bars_all': bars, 'cursor': state['cursor'], 'trades': state['trades'],
        'ret': round(ret * 100, 2), 'bench': round(bench * 100, 2),
        'pnl_amt': round(eq_end - state['equity0'], 2),
        'alpha': round(alpha * 100, 2), 'mdd': round(mdd * 100, 2),
        'n_trades': len([t for t in state['trades'] if t['side'] == 'sell']),
        'grade': grade, 'remark': remark, 'per_trade': per_trade,
        'equity': state['equity'],
    }


@app.route('/')
def index():
    resp = make_response(render_template('practice.html'))
    resp.headers['Cache-Control'] = 'no-store'   # 迭代期: 浏览器缓存旧HTML导致改版"没变化"
    return resp


@app.route('/api/new', methods=['POST'])
def api_new():
    with LOCK:
        user = _player()
        old = SESSIONS.get(user)
        if old and not old['done']:
            # 弃局结算(12/08资金跨局): 中途放弃的对局按当前权益结转
            _settle_capital(user, old['cash'] + old['shares'] * old['bars'][old['cursor']]['c'])
        st = _new_session(_capital(user))
        if st is None:
            return jsonify({'ok': False, 'msg': '随机抽取失败(行情源忙), 再点一次'}), 500
        st['equity0'] = _capital(user)
        st['user'] = user
        SESSIONS[user] = st
        return jsonify({'ok': True, **_public(st)})


@app.route('/api/next', methods=['POST'])
def api_next():
    user = _player()
    with LOCK:
        st = SESSIONS.get(user)
        if not st or st['done']:
            return jsonify({'ok': False, 'msg': '无进行中的会话'}), 400
        if st['cursor'] + 1 >= CTX + PLAY:
            return jsonify({'ok': False, 'msg': '可操作K线已用完, 请揭晓'}), 400
        st['cursor'] += 1
        bar = st['bars'][st['cursor']]
        st['frozen'] = 0                     # 解冻昨买(T+1): 今日尾盘可卖
        eq = st['cash'] + st['shares'] * bar['c']
        st['equity'].append([st['cursor'], round(eq, 2)])
        ended = st['cursor'] + 1 >= CTX + PLAY
        return jsonify({'ok': True, **_public(st, ended=ended)})


@app.route('/api/action', methods=['POST'])
def api_action():
    data = request.get_json(force=True)
    side, ratio = data.get('side'), float(data.get('ratio', 1.0))
    ratio = min(max(ratio, 0.01), 1.0)
    user = _player()
    with LOCK:
        st = SESSIONS.get(user)
        if not st or st['done']:
            return jsonify({'ok': False, 'msg': '无进行中的会话'}), 400
        if st['cursor'] >= CTX + PLAY:
            return jsonify({'ok': False, 'msg': '可操作K线已用完, 请揭晓'}), 400
        if side == 'sell' and st['shares'] <= 0:
            return jsonify({'ok': False, 'msg': '无可卖持仓'}), 400
        if side == 'buy' and st['cash'] < 1000:
            return jsonify({'ok': False, 'msg': '现金不足'}), 400
        # 尾盘成交(12/11用户定): 看完当天K线即按当根收盘价成交, 不再挂次开单
        bar = st['bars'][st['cursor']]
        prev_close = st['bars'][st['cursor'] - 1]['c'] if st['cursor'] > 0 else None
        fill = _apply_fill(st, bar['c'], prev_close, side, ratio)
        if fill.get('ok'):
            eq = st['cash'] + st['shares'] * bar['c']
            if st['equity'] and st['equity'][-1][0] == st['cursor']:
                st['equity'][-1][1] = round(eq, 2)
            else:
                st['equity'].append([st['cursor'], round(eq, 2)])
        return jsonify({'ok': True, **_public(st, fill=fill)})


@app.route('/api/finish', methods=['POST'])
def api_finish():
    user = _player()
    with LOCK:
        st = SESSIONS.get(user)
        if not st:
            return jsonify({'ok': False, 'msg': '无会话'}), 400
        if not st['done']:
            st['done'] = True
        _eq_end = st['cash'] + st['shares'] * st['bars'][st['cursor']]['c']
        _settle_capital(user, _eq_end)   # 揭晓结算: 权益结转下一局(12/08)
        return jsonify({'ok': True, **_settle(st)})



