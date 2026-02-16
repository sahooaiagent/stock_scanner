"""
Stock Market Scanner - AMA Pro Strategy
Scans Indian (NSE/BSE) and US (NASDAQ/NYSE) stocks using
Adaptive EMA crossover signals via TradingView or Yahoo Finance data.
"""

import asyncio
import numpy as np
import pandas as pd
import json
import time
import datetime
import warnings
import sys
import os
import requests
from typing import Dict, List, Optional, Tuple, Any
from dataclasses import dataclass, field, asdict
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import aiosmtplib
import argparse
import yfinance as yf
from tvDatafeed import TvDatafeed, Interval

warnings.filterwarnings("ignore")

# =============================================================================
# Configuration
# =============================================================================

@dataclass
class ScannerConfig:
    """Scanner configuration"""
    exchange: str = 'NSE'
    symbols_file: str = 'symbols/nse_nifty50.json'
    timeframes: List[str] = field(default_factory=lambda: ['1h', '4h', '1d'])
    max_concurrent_symbols: int = 10
    cache_ttl_seconds: int = 60
    request_delay: float = 0.2  # Delay between requests
    data_source: str = 'tradingview'  # 'tradingview' or 'yahoo'

    # TradingView credentials (env vars)
    tv_username: str = os.environ.get('TV_USERNAME', 'sahooss@gmail.com')
    tv_password: str = os.environ.get('TV_PASSWORD', 'Gelli918207%')

    # Email
    gmail_user: str = 'sahooaiagent@gmail.com'
    gmail_password: str = os.environ.get('GMAIL_APP_PASSWORD', '')
    receiver_email: str = 'sahooaiagent@gmail.com'

# TradingView interval mapping
TV_INTERVALS = {
    '1m': Interval.in_1_minute,
    '3m': Interval.in_3_minute,
    '5m': Interval.in_5_minute,
    '15m': Interval.in_15_minute,
    '30m': Interval.in_30_minute,
    '1h': Interval.in_1_hour,
    '2h': Interval.in_2_hour,
    '4h': Interval.in_4_hour,
    '1d': Interval.in_daily,
    '1w': Interval.in_weekly,
    '1M': Interval.in_monthly,
}

# Yahoo Finance interval mapping: our_key -> (yf_interval, yf_period)
# period = how far back to fetch; must be compatible with interval
YF_INTERVALS = {
    '1m':  ('1m',  '7d'),
    '5m':  ('5m',  '60d'),
    '15m': ('15m', '60d'),
    '30m': ('30m', '60d'),
    '1h':  ('1h',  '730d'),
    '1d':  ('1d',  '2y'),
    '1w':  ('1wk', '5y'),
    '1M':  ('1mo', '10y'),
}

# Exchange suffix mapping for Yahoo Finance ticker symbols
YF_EXCHANGE_SUFFIX = {
    'NSE': '.NS',
    'BSE': '.BO',
    'NASDAQ': '',
    'NYSE': '',
}

# =============================================================================
# Data Models
# =============================================================================

@dataclass
class CachedData:
    """Cache entry with TTL"""
    data: Any
    timestamp: float
    ttl: int

    def is_fresh(self) -> bool:
        return (time.time() - self.timestamp) < self.ttl

@dataclass
class Signal:
    """Trading signal"""
    symbol: str
    exchange: str
    timeframe: str
    signal_type: str  # LONG or SHORT
    angle: float
    price: float
    daily_change: float
    timestamp: str
    confidence: float = 0.0
    volume: float = 0.0
    regime: str = ''
    name: str = ''

    def to_dict(self) -> Dict:
        return asdict(self)

# =============================================================================
# Cache Manager (Memory only)
# =============================================================================

class CacheManager:
    def __init__(self):
        self.cache: Dict[str, CachedData] = {}
        self.stats = {'hits': 0, 'misses': 0}

    async def get(self, key: str) -> Optional[Any]:
        if key in self.cache and self.cache[key].is_fresh():
            self.stats['hits'] += 1
            return self.cache[key].data
        self.stats['misses'] += 1
        return None

    async def set(self, key: str, data: Any, ttl: int = 60):
        self.cache[key] = CachedData(data=data, timestamp=time.time(), ttl=ttl)

# =============================================================================
# Technical Analysis Engine (from crypto scanner, unchanged)
# =============================================================================

class TechnicalAnalysisEngine:
    """Vectorized technical indicator calculations"""

    @staticmethod
    def calculate_indicators(df: pd.DataFrame) -> pd.DataFrame:
        df = df.copy()

        df['returns'] = df['close'].pct_change()
        df['log_returns'] = np.log(df['close'] / df['close'].shift(1))

        for period in [8, 10, 12, 14, 16, 18, 20, 21, 26, 30, 34, 38, 42, 47, 50, 55, 200]:
            df[f'ema_{period}'] = df['close'].ewm(span=period, adjust=False).mean()

        df['rsi'] = TechnicalAnalysisEngine.calculate_rsi(df['close'], 14)
        df['ADX'] = TechnicalAnalysisEngine.calculate_adx(df, 14)
        df['ATR'] = TechnicalAnalysisEngine.calculate_atr(df, 14)

        df['bb_middle'] = df['close'].rolling(20).mean()
        bb_std = df['close'].rolling(20).std()
        df['bb_upper'] = df['bb_middle'] + 2 * bb_std
        df['bb_lower'] = df['bb_middle'] - 2 * bb_std

        df['volume_sma'] = df['volume'].rolling(20).mean()
        df['volume_ratio'] = df['volume'] / df['volume_sma']

        exp1 = df['close'].ewm(span=12, adjust=False).mean()
        exp2 = df['close'].ewm(span=26, adjust=False).mean()
        df['macd'] = exp1 - exp2
        df['macd_signal'] = df['macd'].ewm(span=9, adjust=False).mean()

        return df

    @staticmethod
    def calculate_rsi(series: pd.Series, length: int = 14) -> pd.Series:
        delta = series.diff()
        gain = delta.where(delta > 0, 0).fillna(0)
        loss = (-delta.where(delta < 0, 0)).fillna(0)
        avg_gain = gain.ewm(alpha=1/length, adjust=False).mean()
        avg_loss = loss.ewm(alpha=1/length, adjust=False).mean()
        rs = avg_gain / avg_loss
        return 100 - (100 / (1 + rs))

    @staticmethod
    def calculate_atr(df: pd.DataFrame, length: int = 14) -> pd.Series:
        tr1 = df['high'] - df['low']
        tr2 = abs(df['high'] - df['close'].shift())
        tr3 = abs(df['low'] - df['close'].shift())
        tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
        return tr.ewm(alpha=1/length, adjust=False).mean()

    @staticmethod
    def calculate_adx(df: pd.DataFrame, length: int = 14) -> pd.Series:
        high, low, close = df['high'], df['low'], df['close']
        tr1 = high - low
        tr2 = abs(high - close.shift())
        tr3 = abs(low - close.shift())
        tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
        atr = tr.ewm(alpha=1/length, adjust=False).mean()

        up = high - high.shift()
        down = low.shift() - low
        plus_dm = np.where((up > down) & (up > 0), up, 0)
        minus_dm = np.where((down > up) & (down > 0), down, 0)

        plus_di = 100 * (pd.Series(plus_dm, index=high.index).ewm(alpha=1/length, adjust=False).mean() / atr)
        minus_di = 100 * (pd.Series(minus_dm, index=high.index).ewm(alpha=1/length, adjust=False).mean() / atr)

        dx = 100 * abs(plus_di - minus_di) / (plus_di + minus_di)
        return dx.ewm(alpha=1/length, adjust=False).mean()

# =============================================================================
# Signal Detector (from crypto scanner, unchanged)
# =============================================================================

class AMAProSignalDetector:
    """Adaptive EMA crossover signal detection"""

    _FAST_EMA_THRESHOLDS = [(9, 8), (11, 10), (13, 12), (15, 14), (17, 16), (19, 18)]
    _FAST_EMA_DEFAULT = 21
    _SLOW_EMA_THRESHOLDS = [(28, 26), (32, 30), (36, 34), (40, 38), (44, 42), (51, 47)]
    _SLOW_EMA_DEFAULT = 55

    @staticmethod
    def _select_ema_period(adaptive_len: float, thresholds: list, default: int) -> int:
        for threshold, period in thresholds:
            if adaptive_len <= threshold:
                return period
        return default

    async def detect_signals(self, symbol: str, df: pd.DataFrame, timeframe: str) -> List[Signal]:
        signals = []
        if df is None or len(df) < 100:
            return signals

        df = TechnicalAnalysisEngine.calculate_indicators(df)
        signal_result = self._apply_ama_pro_logic(df)

        if signal_result:
            signal_type, angle = signal_result
            daily_change = ((df['close'].iloc[-1] - df['close'].iloc[-2]) / df['close'].iloc[-2]) * 100

            signal = Signal(
                symbol=symbol,
                exchange='',
                timeframe=timeframe,
                signal_type=signal_type,
                angle=angle,
                price=df['close'].iloc[-1],
                daily_change=daily_change,
                timestamp=datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                volume=df['volume'].iloc[-1],
                regime='unknown'
            )
            signals.append(signal)

        return signals

    def _apply_ama_pro_logic(self, df: pd.DataFrame) -> Optional[Tuple[str, float]]:
        """
        Adaptive EMA Pro signal logic:
        - Checks only the PREVIOUS completed candle (index -2, skipping forming candle)
        - BUY: Fast EMA crosses ABOVE slow EMA
        - SELL: Fast EMA crosses BELOW slow EMA
        """
        i_adxThreshold = 25
        i_volLookback = 50

        df['hist_vol'] = df['log_returns'].rolling(window=i_volLookback).std() * np.sqrt(252) * 100
        df['hist_vol_mean'] = df['hist_vol'].rolling(window=i_volLookback).mean()
        df['vol_ratio'] = df['hist_vol'] / df['hist_vol_mean']

        df['volRegime'] = np.select(
            [df['vol_ratio'] > 1.3, df['vol_ratio'] < 0.7],
            ['High', 'Low'], default='Normal'
        )
        df['trendRegime'] = np.where(df['ADX'] > i_adxThreshold, 'Trending', 'Ranging')

        trend_up = (df['close'] > df['ema_20']) & (df['ema_20'] > df['ema_50']) & (df['ema_50'] > df['ema_200'])
        trend_down = (df['close'] < df['ema_20']) & (df['ema_20'] < df['ema_50']) & (df['ema_50'] < df['ema_200'])
        df['directionRegime'] = np.select([trend_up, trend_down], ['Bullish', 'Bearish'], default='Neutral')

        i_emaFastMin, i_emaFastMax = 8, 21
        i_emaSlowMin, i_emaSlowMax = 21, 55

        vol_adjust = np.select(
            [df['volRegime'] == 'High', df['volRegime'] == 'Low'],
            [0.7, 1.3], default=1.0
        )
        trend_adjust = np.where(df['trendRegime'] == 'Trending', 0.8, 1.2)
        combined_adjust = vol_adjust * trend_adjust * 1.2 * 1.0
        adjust_factor = np.clip(1.0 / combined_adjust, 0.5, 1.5)

        fast_range = i_emaFastMax - i_emaFastMin
        slow_range = i_emaSlowMax - i_emaSlowMin

        adaptive_fast_len = i_emaFastMin + fast_range * (1 - adjust_factor)
        adaptive_slow_len = i_emaSlowMin + slow_range * (1 - adjust_factor)
        adaptive_slow_len = np.maximum(adaptive_slow_len, adaptive_fast_len + 5)

        df['_adaptive_fast_len'] = adaptive_fast_len
        df['_adaptive_slow_len'] = adaptive_slow_len

        n = len(df)
        abs_idx = n - 2

        if abs_idx < 1:
            return None

        fast_len_val = df['_adaptive_fast_len'].iat[abs_idx]
        slow_len_val = df['_adaptive_slow_len'].iat[abs_idx]

        fast_period = self._select_ema_period(fast_len_val, self._FAST_EMA_THRESHOLDS, self._FAST_EMA_DEFAULT)
        slow_period = self._select_ema_period(slow_len_val, self._SLOW_EMA_THRESHOLDS, self._SLOW_EMA_DEFAULT)

        fast_col = f'ema_{fast_period}'
        slow_col = f'ema_{slow_period}'

        fast_curr = df[fast_col].iat[abs_idx]
        slow_curr = df[slow_col].iat[abs_idx]
        fast_prev = df[fast_col].iat[abs_idx - 1]
        slow_prev = df[slow_col].iat[abs_idx - 1]

        is_long_crossover = (fast_curr > slow_curr) and (fast_prev <= slow_prev)
        is_short_crossover = (fast_curr < slow_curr) and (fast_prev >= slow_prev)

        if not is_long_crossover and not is_short_crossover:
            return None

        candle = df.iloc[-2]
        direction = candle['directionRegime']
        trend = candle['trendRegime']
        is_choppy = (trend == 'Ranging') and (direction == 'Neutral')

        ema_sep_pct = abs(fast_curr - slow_curr) / candle['close'] * 100
        ema_sep_valid = ema_sep_pct >= 0.15

        if is_long_crossover:
            price_confirms = candle['close'] >= fast_curr * 0.998
            if direction == 'Bearish' or not ema_sep_valid or not price_confirms or is_choppy:
                return None
            angle = self._calculate_crossover_angle(df, fast_col, slow_col, abs_idx)
            return ("LONG", angle)

        if is_short_crossover:
            price_confirms = candle['close'] <= fast_curr * 1.002
            if direction == 'Bullish' or not ema_sep_valid or not price_confirms or is_choppy:
                return None
            angle = self._calculate_crossover_angle(df, fast_col, slow_col, abs_idx)
            return ("SHORT", angle)

        return None

    def _calculate_crossover_angle(self, df: pd.DataFrame, fast_col: str, slow_col: str, abs_idx: int) -> float:
        angle_lookback = min(3, abs_idx)
        if angle_lookback > 0:
            fast_slope = (df[fast_col].iat[abs_idx] - df[fast_col].iat[abs_idx - angle_lookback]) / angle_lookback
            slow_slope = (df[slow_col].iat[abs_idx] - df[slow_col].iat[abs_idx - angle_lookback]) / angle_lookback
            slope_diff = (fast_slope - slow_slope) / df['close'].iat[abs_idx]
            return float(np.degrees(np.arctan(slope_diff * 100)))
        return 0.0

# =============================================================================
# Yahoo Finance Data Fetcher
# =============================================================================

class YahooFinanceDataFetcher:
    """Fetches OHLCV data from Yahoo Finance"""

    def __init__(self, config: ScannerConfig, cache: CacheManager):
        self.config = config
        self.cache = cache
        self.executor = ThreadPoolExecutor(max_workers=5)

    def get_symbols(self) -> List[Dict]:
        """Load symbols from JSON file"""
        symbols_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), self.config.symbols_file)
        with open(symbols_path, 'r') as f:
            return json.load(f)

    def _get_yf_ticker(self, symbol: str, exchange: str, yf_override: str = '') -> str:
        """Convert symbol+exchange to Yahoo Finance ticker format"""
        suffix = YF_EXCHANGE_SUFFIX.get(exchange, '')
        ticker_base = yf_override if yf_override else symbol
        return f"{ticker_base}{suffix}"

    def _fetch_sync(self, ticker: str, yf_interval: str, yf_period: str) -> Optional[pd.DataFrame]:
        """Synchronous fetch from Yahoo Finance with retry"""
        for attempt in range(3):
            try:
                t = yf.Ticker(ticker)
                df = t.history(period=yf_period, interval=yf_interval)
                if df is not None and not df.empty and len(df) >= 50:
                    return df
                if attempt < 2:
                    time.sleep(0.5)
            except Exception:
                if attempt < 2:
                    time.sleep(1)
        return None

    async def fetch_ohlcv(self, symbol: str, exchange: str, timeframe: str, yf_symbol: str = '') -> Optional[pd.DataFrame]:
        """Fetch OHLCV data from Yahoo Finance"""
        cache_key = f"ohlcv:{exchange}:{symbol}:{timeframe}"

        cached = await self.cache.get(cache_key)
        if cached is not None:
            return cached

        try:
            interval_info = YF_INTERVALS.get(timeframe)
            if not interval_info:
                return None
            yf_interval, yf_period = interval_info

            ticker = self._get_yf_ticker(symbol, exchange, yf_symbol)

            loop = asyncio.get_event_loop()
            df = await loop.run_in_executor(
                self.executor,
                lambda: self._fetch_sync(ticker, yf_interval, yf_period)
            )

            if df is None or df.empty:
                return None

            # Normalize column names to lowercase
            df.columns = [c.lower() for c in df.columns]

            # Keep only OHLCV columns
            required = ['open', 'high', 'low', 'close', 'volume']
            for col in required:
                if col not in df.columns:
                    return None
            df = df[required]

            await self.cache.set(cache_key, df, ttl=self.config.cache_ttl_seconds)

            # Rate limiting delay
            await asyncio.sleep(self.config.request_delay)

            return df

        except Exception as e:
            print(f"  Error fetching {exchange}:{symbol}: {e}")
            return None

# =============================================================================
# TradingView Data Fetcher (with token injection for Pro accounts)
# =============================================================================

class TradingViewDataFetcher:
    """Fetches OHLCV data from TradingView using Pro account"""

    def __init__(self, config: ScannerConfig, cache: CacheManager):
        self.config = config
        self.cache = cache
        self.executor = ThreadPoolExecutor(max_workers=3)
        self.tv = self._create_connection()

    def _login_and_get_token(self) -> Optional[str]:
        """Login to TradingView with proper headers to bypass CAPTCHA block"""
        try:
            data = {
                'username': self.config.tv_username,
                'password': self.config.tv_password,
                'remember': 'on'
            }
            headers = {
                'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36',
                'Referer': 'https://www.tradingview.com'
            }
            r = requests.post(
                'https://www.tradingview.com/accounts/signin/',
                data=data, headers=headers
            )
            resp = r.json()
            if resp.get('error') == '':
                token = resp.get('user', {}).get('auth_token', '')
                if token:
                    username = resp.get('user', {}).get('username', '')
                    print(f"  Logged in to TradingView as {username} (Pro)")
                    return token
            else:
                print(f"  TradingView login error: {resp.get('error', 'unknown')}")
        except Exception as e:
            print(f"  TradingView login failed: {e}")
        return None

    def _create_connection(self) -> TvDatafeed:
        """Create TvDatafeed with injected auth token"""
        token = self._login_and_get_token()
        tv = TvDatafeed()  # Create nologin instance
        if token:
            tv.token = token  # Inject real token
        else:
            print("  Falling back to TradingView nologin mode")
        return tv

    def _reconnect(self):
        """Reconnect WebSocket without re-logging in (preserves token)"""
        try:
            saved_token = self.tv.token
            self.tv = TvDatafeed()  # New nologin instance
            self.tv.token = saved_token  # Reuse existing token
        except Exception:
            pass

    def get_symbols(self) -> List[Dict]:
        """Load symbols from JSON file"""
        symbols_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), self.config.symbols_file)
        with open(symbols_path, 'r') as f:
            return json.load(f)

    def _fetch_sync(self, symbol: str, exchange: str, interval) -> Optional[pd.DataFrame]:
        """Synchronous fetch with retry and reconnection"""
        for attempt in range(3):
            try:
                df = self.tv.get_hist(
                    symbol=symbol,
                    exchange=exchange,
                    interval=interval,
                    n_bars=300
                )
                if df is not None and not df.empty:
                    return df
                if attempt < 2:
                    time.sleep(1)
                    self._reconnect()
            except Exception:
                if attempt < 2:
                    time.sleep(1)
                    self._reconnect()
        return None

    async def fetch_ohlcv(self, symbol: str, exchange: str, timeframe: str, yf_symbol: str = '') -> Optional[pd.DataFrame]:
        """Fetch OHLCV data from TradingView"""
        cache_key = f"ohlcv:{exchange}:{symbol}:{timeframe}"

        cached = await self.cache.get(cache_key)
        if cached is not None:
            return cached

        try:
            interval = TV_INTERVALS.get(timeframe, Interval.in_1_hour)

            loop = asyncio.get_event_loop()
            df = await loop.run_in_executor(
                self.executor,
                lambda: self._fetch_sync(symbol, exchange, interval)
            )

            if df is None or df.empty:
                return None

            # Drop the 'symbol' column that tvdatafeed adds
            if 'symbol' in df.columns:
                df = df.drop(columns=['symbol'])

            # Ensure correct column names
            df.columns = ['open', 'high', 'low', 'close', 'volume']

            await self.cache.set(cache_key, df, ttl=self.config.cache_ttl_seconds)
            await asyncio.sleep(self.config.request_delay)

            return df

        except Exception as e:
            print(f"  Error fetching {exchange}:{symbol}: {e}")
            return None

# =============================================================================
# Stock Scanner
# =============================================================================

class StockScanner:
    """Main scanner engine for stocks"""

    def __init__(self, config: ScannerConfig):
        self.config = config
        self.cache = CacheManager()
        if config.data_source == 'tradingview':
            self.data_fetcher = TradingViewDataFetcher(config, self.cache)
        else:
            self.data_fetcher = YahooFinanceDataFetcher(config, self.cache)
        self.detector = AMAProSignalDetector()
        self.signals: List[Signal] = []

    async def scan_symbol(self, symbol_data: Dict, timeframe: str) -> List[Signal]:
        """Scan a single stock"""
        symbol = symbol_data['symbol']
        exchange = symbol_data['exchange']
        name = symbol_data.get('name', symbol)

        yf_symbol = symbol_data.get('yf_symbol', '')
        df = await self.data_fetcher.fetch_ohlcv(symbol, exchange, timeframe, yf_symbol)
        if df is None or df.empty:
            return []

        signals = await self.detector.detect_signals(symbol, df, timeframe)

        for signal in signals:
            signal.exchange = exchange
            signal.name = name

        return signals

    async def run_scan(self):
        """Main scan execution"""
        print("🔍 Loading stock symbols...")
        symbols = self.data_fetcher.get_symbols()
        print(f"📊 Found {len(symbols)} stocks ({self.config.exchange})")

        all_signals = []

        for timeframe in self.config.timeframes:
            print(f"\n⏰ Scanning timeframe: {timeframe}")
            tf_signals = []

            # Process sequentially (TvDatafeed uses single WebSocket)
            for idx, sym in enumerate(symbols):
                try:
                    result = await self.scan_symbol(sym, timeframe)
                    if result:
                        tf_signals.extend(result)
                        for sig in result:
                            print(f"  🔔 SIGNAL FOUND: {sig.symbol} ({sig.name}) → {sig.signal_type}")
                except Exception as e:
                    print(f"  Error scanning {sym['symbol']}: {e}")
                if (idx + 1) % 10 == 0:
                    print(f"  Scanned {idx + 1}/{len(symbols)} stocks...")

            all_signals.extend(tf_signals)
            print(f"  Found {len(tf_signals)} signals")

        self.signals = all_signals
        print(f"\n📊 Total signals found: {len(all_signals)}")
        return all_signals

    async def save_results(self):
        """Save results to JSON and send email"""
        scan_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        results_data = {
            "scan_time": scan_time,
            "total_signals": len(self.signals),
            "signals": [s.to_dict() for s in self.signals]
        }

        results_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scan_results.json")
        with open(results_file, "w") as f:
            json.dump(results_data, f, indent=2)
        print(f"💾 Results saved to scan_results.json ({len(self.signals)} signals)")

        if self.config.gmail_password:
            await self.send_email_notification()
        else:
            print("⚠️ Gmail password not set. Set GMAIL_APP_PASSWORD env variable to enable email.")

    async def send_email_notification(self):
        """Send email with results"""
        try:
            message = MIMEMultipart()
            message["From"] = self.config.gmail_user
            message["To"] = self.config.receiver_email

            if self.signals:
                message["Subject"] = f"Stock Scanner: {len(self.signals)} Signals Found"
                body = f"Stock Scanner detected {len(self.signals)} signals:\n\n"
                for signal in self.signals[:20]:
                    body += f"  {signal.symbol} ({signal.name}) [{signal.exchange}:{signal.timeframe}] "
                    body += f"{signal.signal_type} Angle: {signal.angle:.1f}\n"
            else:
                message["Subject"] = "Stock Scanner: No Signals Detected"
                body = "No signals detected in this scan."

            message.attach(MIMEText(body, "plain"))

            await aiosmtplib.send(
                message,
                hostname="smtp.gmail.com",
                port=465,
                username=self.config.gmail_user,
                password=self.config.gmail_password,
                use_tls=True
            )
            print("📧 Email notification sent")

        except Exception as e:
            print(f"❌ Failed to send email: {e}")

# =============================================================================
# Main Entry Point
# =============================================================================

async def main():
    parser = argparse.ArgumentParser(description="Stock Market Scanner - AMA Pro Strategy")
    parser.add_argument('--exchange', type=str, default='NSE',
                        choices=['NSE', 'BSE', 'NASDAQ', 'NYSE'])
    parser.add_argument('--symbols-file', type=str, default='symbols/nse_nifty50.json')
    parser.add_argument('--timeframes', type=str, default='1h,4h,1d')
    parser.add_argument('--concurrent', type=int, default=10)
    parser.add_argument('--source', type=str, default='tradingview',
                        choices=['tradingview', 'yahoo'],
                        help='Data source: tradingview (Pro) or yahoo (free)')

    args = parser.parse_args()

    config = ScannerConfig(
        exchange=args.exchange,
        symbols_file=args.symbols_file,
        timeframes=[tf.strip() for tf in args.timeframes.split(',')],
        max_concurrent_symbols=args.concurrent,
        data_source=args.source,
    )

    scanner = StockScanner(config)

    print("🚀 Stock Market Scanner (AMA Pro Strategy)")
    print(f"  Data Source: {config.data_source.upper()}")
    print(f"  Exchange: {config.exchange}")
    print(f"  Symbols: {config.symbols_file}")
    print(f"  Timeframes: {', '.join(config.timeframes)}")
    print()

    try:
        await scanner.run_scan()
        await scanner.save_results()
    except KeyboardInterrupt:
        print("\n🛑 Scan interrupted")

    print("\n✅ Done")

if __name__ == "__main__":
    asyncio.run(main())
