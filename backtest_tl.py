"""BBPI + Stoch RSI AYLIK TL YATIRIM BACKTEST'i (canlı/paper-trade DEĞİL).

Senaryo: --start tarihinden itibaren her ayın --day gününde (TR saati) --amount TL
yatırılır. TL o anki USDT/TRY kuruyla USDT'ye çevrilir (çevrim komisyonu yok sayılır)
ve papertrade.py ile BİREBİR aynı kural SOLUSDT üzerinde uygulanır:

  Giriş: BBPI <= 35 iken Stoch %K, %D'yi yukarı keser (K[önceki] < 40) -> tüm nakitle al
  Çıkış: Fiyat >= breakeven VE BBPI >= 65 iken %K, %D'yi aşağı keserse sat
         (stop-loss yok, zararına satış yok)
  Komisyon: %0.1/yön

Yatırma günü pozisyon açıksa para o anki fiyattan pozisyona eklenir (ortalama maliyet
yeniden hesaplanır, backtest.py --inject ile aynı davranış); pozisyon yoksa nakitte
bekler ve bir sonraki giriş sinyalinde yatırılır.

Göstergeler (P&F geçmişe bağımlı) canlı motorun bootstrap derinliği kadar önceki
veriyle ısıtılır; işlemler sadece --start'tan sonra simüle edilir.

Kullanım:
  bpi_env/bin/python backtest_tl.py                         # 15m, 1h, 4h hepsi
  bpi_env/bin/python backtest_tl.py --tf 5m                 # 5m (kutu % doğrulanmadı, 0.10)
  bpi_env/bin/python backtest_tl.py --tf 4h --start 2026-07-15 --amount 10000 --day 15
"""
import argparse
import os
import time
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
from binance.client import Client

from bbpi import BBPI_ExactMatch
from papertrade import (BOOTSTRAP_DAYS, BULL_ZONE, EXIT_ZONE, FEE, K_MAX,
                        PCT_BY_TF, TARGET_COIN, TF_MS, TR_TZ)

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')

# 5m sadece backtest için (canlı botta yok). Kutu yüzdesi doğrulanmadı, 15m ile aynı (0.10)
# alındı; ısınma 15m'nin 125 günüyle aynı bar sayısına (~12.000) denk gelen 42 gün.
PCT_BY_TF = {'5m': 0.10, **PCT_BY_TF}
TF_MS = {'5m': 300_000, **TF_MS}
BOOTSTRAP_DAYS = {'5m': 42, **BOOTSTRAP_DAYS}


def ts_tr(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, TR_TZ)


def fetch_closes(client: Client, calc: BBPI_ExactMatch, tf: str, start_ms: int) -> pd.DataFrame:
    """start_ms'ten itibaren sadece KAPANMIŞ barları çeker (hedef coinin zaman eksenine hizalı)."""
    now_ms = int(time.time() * 1000)
    tf_ms = TF_MS[tf]
    symbols = [TARGET_COIN] + [s for s in calc.coins if s != TARGET_COIN]
    df = None
    for i, symbol in enumerate(symbols, 1):
        print(f"\r[{tf}] [{i}/{len(symbols)}] {symbol} çekiliyor...   ", end='', flush=True)
        kl = client.get_historical_klines(symbol, tf, start_ms)
        kl = [k for k in kl if int(k[0]) + tf_ms <= now_ms]
        s = pd.Series([float(k[4]) for k in kl], index=[int(k[0]) for k in kl], dtype=float)
        s = s[~s.index.duplicated(keep='last')]
        if df is None:
            df = pd.DataFrame(index=s.index)
        df[symbol] = s.reindex(df.index)
    print(f"\r[{tf}] {len(df)} yeni bar çekildi.{' ' * 30}")
    return df


def load_closes(client: Client, calc: BBPI_ExactMatch, tf: str, warm_ms: int) -> pd.DataFrame:
    """Kapanış verisini data/bt_closes_<tf>.parquet önbelleğinden okur, sadece eksik yeni
    barları Binance'ten tamamlar. Önbellek yoksa ya da warm_ms'e kadar geri gitmiyorsa
    baştan indirir. papertrade.py'nin closes_<tf>.parquet dosyalarına dokunmaz."""
    path = os.path.join(DATA_DIR, f'bt_closes_{tf}.parquet')
    tf_ms = TF_MS[tf]
    cache = pd.read_parquet(path) if os.path.exists(path) else None
    if cache is not None and int(cache.index[0]) <= warm_ms + tf_ms:
        add = fetch_closes(client, calc, tf, int(cache.index[-1]) + tf_ms)
        # yeni barda veri vermeyen sembol önceki kapanışı taşır
        df = pd.concat([cache, add]).ffill().fillna(0.0)
    else:
        print(f"[{tf}] önbellek yok ya da yetersiz, baştan indiriliyor...")
        df = fetch_closes(client, calc, tf, warm_ms).ffill().fillna(0.0)
    df = df[~df.index.duplicated(keep='last')]
    df.to_parquet(path)
    # P&F geçmişe bağımlı: her çalıştırmada aynı noktadan ısınsın diye warm_ms'ten kes
    return df[df.index >= warm_ms]


def fetch_usdttry(client: Client, start_ms: int) -> pd.Series:
    kl = client.get_historical_klines('USDTTRY', '1h', start_ms)
    s = pd.Series([float(k[4]) for k in kl], index=[int(k[0]) for k in kl])
    return s[~s.index.duplicated(keep='last')]


def rate_at(usdttry: pd.Series, ms: int) -> float:
    s = usdttry[usdttry.index <= ms]
    return float(s.iloc[-1]) if len(s) else float(usdttry.iloc[0])


def simulate(df: pd.DataFrame, calc: BBPI_ExactMatch, start_ms: int, usdttry: pd.Series,
             amount_tl: float, day: int, mode: str = 'kosullu'):
    n = len(df)
    bull_sum = np.zeros(n)
    for ticker, tick in calc.coins.items():
        _, _, buyon = calc._calculate_pnf(df[ticker].values, tick, is_bpi_layer=False)
        bull_sum += buyon
    bpi, _, _ = calc._calculate_pnf(100.0 * bull_sum / len(calc.coins), tick=2.0, is_bpi_layer=True)
    k, d = calc.calculate_stoch_rsi_tv(df[TARGET_COIN])
    k, d = k.to_numpy(), d.to_numpy()
    close = df[TARGET_COIN].to_numpy()
    times = df.index.to_numpy()

    cash = 0.0
    position = None
    trades, deposits = [], []
    done_months = set()

    first = int(np.searchsorted(times, start_ms))
    for i in range(max(first, 1), n):
        t = ts_tr(int(times[i]))
        if t.day == day and (t.year, t.month) not in done_months:
            done_months.add((t.year, t.month))
            rate = rate_at(usdttry, int(times[i]))
            usdt = amount_tl / rate
            # kosullu: sadece açık pozisyon zarardaysa (o an satılsa net değer < maliyet) eklenir;
            # kârdaysa para nakitte bekler ve pozisyon kapandıktan sonraki ilk girişte kullanılır
            add = position is not None and (
                mode == 'ekle' or position['qty'] * close[i] * (1 - FEE) < position['cost'])
            deposits.append({'tarih': t, 'tl': amount_tl, 'kur': rate, 'usdt': usdt,
                             'pozisyon_acik': position is not None, 'pozisyona_eklendi': add})
            if add:
                position['qty'] += usdt / (close[i] * (1 + FEE))
                position['cost'] += usdt
                position['entry_price'] = position['cost'] / (position['qty'] * (1 + FEE))
                position['breakeven'] = position['cost'] / (position['qty'] * (1 - FEE))
                position['adds'] += 1
            else:
                cash += usdt

        if position is not None:
            if (close[i] >= position['breakeven'] and bpi[i] >= EXIT_ZONE
                    and not np.isnan(k[i - 1]) and not np.isnan(d[i - 1])
                    and k[i - 1] >= d[i - 1] and k[i] < d[i]):
                proceeds = position['qty'] * close[i] * (1 - FEE)
                rate = rate_at(usdttry, int(times[i]))
                pnl = proceeds - position['cost']
                trades.append({
                    'giris_zamani': position['entry_time'], 'cikis_zamani': t,
                    'giris_fiyati': position['entry_price'], 'cikis_fiyati': close[i],
                    'ek_yatirim': position['adds'],
                    'maliyet_usdt': position['cost'], 'gelir_usdt': proceeds,
                    'kar_usdt': pnl, 'kar_tl': pnl * rate,
                    'kar_pct': (proceeds / position['cost'] - 1) * 100.0,
                })
                cash += proceeds
                position = None
            continue

        if cash <= 0 or np.isnan(k[i]) or np.isnan(d[i]) or np.isnan(k[i - 1]) or np.isnan(d[i - 1]):
            continue
        if bpi[i] <= BULL_ZONE and k[i - 1] <= d[i - 1] and k[i] > d[i] and k[i - 1] < K_MAX:
            position = {'entry_time': t, 'entry_price': close[i],
                        'qty': cash / (close[i] * (1 + FEE)), 'cost': cash,
                        'breakeven': close[i] * (1 + FEE) / (1 - FEE), 'adds': 0}
            cash = 0.0

    return trades, deposits, cash, position, close[-1], ts_tr(int(times[-1]))


def report(tf, trades, deposits, cash, position, last_price, last_time, rate_now):
    dep_tl = sum(x['tl'] for x in deposits)
    dep_usdt = sum(x['usdt'] for x in deposits)
    pos_val = position['qty'] * last_price * (1 - FEE) if position else 0.0
    value_usdt = cash + pos_val
    value_tl = value_usdt * rate_now
    strat_usdt = value_usdt - dep_usdt

    print('\n' + '=' * 78)
    print(f"{TARGET_COIN} {tf} — aylık {deposits[0]['tl']:,.0f} TL (son bar {last_time:%d.%m.%Y %H:%M} TR)")
    print('=' * 78)
    print("Yatırımlar:")
    for x in deposits:
        if x['pozisyona_eklendi']:
            note = 'zarardaki açık pozisyona eklendi'
        elif x['pozisyon_acik']:
            note = 'pozisyon kârda, nakitte bekliyor'
        else:
            note = 'nakde eklendi'
        print(f"  {x['tarih']:%d.%m.%Y %H:%M}  {x['tl']:>9,.0f} TL @ {x['kur']:.3f} = "
              f"{x['usdt']:>8.2f} USDT  ({note})")
    print("İşlemler (kapanan):")
    if not trades:
        print("  Kapanan işlem yok.")
    for j, tr in enumerate(trades, 1):
        print(f"  {j:>2}. {tr['giris_zamani']:%d.%m %H:%M} -> {tr['cikis_zamani']:%d.%m %H:%M} | "
              f"{tr['giris_fiyati']:.2f} -> {tr['cikis_fiyati']:.2f} | {tr['kar_pct']:+6.2f}% | "
              f"{tr['kar_usdt']:+8.2f} USDT ({tr['kar_tl']:+10,.0f} TL)"
              + (f" | +{tr['ek_yatirim']} ek yatırım" if tr['ek_yatirim'] else ''))
    if position:
        upnl = (pos_val / position['cost'] - 1) * 100.0
        print(f"  AÇIK: {position['entry_time']:%d.%m %H:%M} ort. maliyet {position['entry_price']:.2f} "
              f"| güncel {last_price:.2f} | {upnl:+.2f}% "
              f"({pos_val - position['cost']:+.2f} USDT) — breakeven {position['breakeven']:.2f}")
    realized = sum(tr['kar_usdt'] for tr in trades)
    print('-' * 78)
    print(f"Toplam yatırılan     : {dep_tl:,.0f} TL  (= {dep_usdt:,.2f} USDT, yatırma anı kurlarıyla)")
    print(f"Güncel değer         : {value_usdt:,.2f} USDT = {value_tl:,.0f} TL (kur {rate_now:.3f})"
          f"  [nakit {cash:,.2f} + pozisyon {pos_val:,.2f}]")
    print(f"Realize kâr          : {realized:+,.2f} USDT ({realized * rate_now:+,.0f} TL)")
    print(f"Strateji kâr/zararı  : {strat_usdt:+,.2f} USDT ({strat_usdt / dep_usdt * 100:+.2f}%)"
          f" = {strat_usdt * rate_now:+,.0f} TL (açık pozisyon dahil)")
    print(f"TL bazında toplam    : {value_tl - dep_tl:+,.0f} TL ({(value_tl / dep_tl - 1) * 100:+.2f}%)"
          f"  (kur artışı etkisi dahil)")
    return {'tf': tf, 'yatirilan_tl': dep_tl, 'yatirilan_usdt': dep_usdt, 'deger_usdt': value_usdt,
            'deger_tl': value_tl, 'strateji_kar_usdt': strat_usdt, 'tl_kar': value_tl - dep_tl,
            'islem': len(trades), 'acik_pozisyon': position is not None}


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--start', default='2026-07-15', help='İlk yatırma tarihi (YYYY-AA-GG, TR)')
    p.add_argument('--amount', type=float, default=10000.0, help='Her ay yatırılan TL')
    p.add_argument('--day', type=int, default=15, help='Ayın kaçında yatırılacak')
    p.add_argument('--tf', nargs='+', default=['15m', '1h', '4h'], choices=list(PCT_BY_TF))
    p.add_argument('--mod', default='kosullu', choices=['kosullu', 'ekle'],
                   help='kosullu: sadece zarardaki açık pozisyona ekle (varsayılan); '
                        'ekle: açık pozisyona her durumda ekle')
    args = p.parse_args()

    start = datetime.strptime(args.start, '%Y-%m-%d').replace(tzinfo=TR_TZ)
    start_ms = int(start.timestamp() * 1000)
    client = Client()
    usdttry = fetch_usdttry(client, start_ms - 86_400_000)
    rate_now = float(client.get_symbol_ticker(symbol='USDTTRY')['price'])
    os.makedirs(DATA_DIR, exist_ok=True)

    summary = []
    for tf in args.tf:
        calc = BBPI_ExactMatch(target_coin=TARGET_COIN, timeframe=tf, percentage=PCT_BY_TF[tf])
        warm_ms = int((start - timedelta(days=BOOTSTRAP_DAYS[tf])).timestamp() * 1000)
        df = load_closes(client, calc, tf, warm_ms)
        res = simulate(df, calc, start_ms, usdttry, args.amount, args.day, args.mod)
        summary.append(report(tf, *res, rate_now))
        trades = res[0]
        if trades:
            out = os.path.join(DATA_DIR, f'backtest_tl_{tf}_trades.csv')
            pd.DataFrame(trades).to_csv(out, index=False)
            print(f"İşlemler kaydedildi: {out}")

    print('\n' + '=' * 78 + '\nÖZET')
    print(pd.DataFrame(summary).round(2).to_string(index=False))


if __name__ == '__main__':
    main()
