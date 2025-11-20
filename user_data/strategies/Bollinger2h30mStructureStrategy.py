# pragma pylint: disable=missing-docstring, invalid-name, pointless-string-statement
# flake8: noqa: F401
# isort: skip_file
# --- Do not remove these libs ---
import numpy as np
import pandas as pd
from pandas import DataFrame
from datetime import datetime, timedelta, timezone
from pathlib import Path
import talib.abstract as ta
from freqtrade.strategy import (BooleanParameter, CategoricalParameter,
                                DecimalParameter, IStrategy, IntParameter, informative, merge_informative_pair)
import freqtrade.vendor.qtpylib.indicators as qtpylib
from freqtrade.persistence import Trade
from typing import Optional, Union
import logging

logger = logging.getLogger(__name__)


class Bollinger2h30mStructureStrategy(IStrategy):
    """
    2小时布林带扩张 + 30分钟结构确认策略（精确版 + 均线趋势过滤）

    策略逻辑：
    0. 【新增】趋势过滤：30m收盘价 > N个30分钟均线（默认2000个30分钟=1000小时，可配置，确保在上升趋势中交易）
    1. 2h布林带宽度≤5.5%（缩口）- 使用2h实时数据
    2. 实时价格突破布林上轨（强势信号）- 使用high判断
    3. 从2h周期起始点开始合并30m K线，检测HLH形态
    4. 入场：Armed状态下首个HLH信号触发
    5. Armed周期管理：
       - 开始：价格>均线 + 缩口 + 突破上轨
       - 结束：跌破下轨 或 硬止损-2%（基于真实入场价） 或 结构转弱（>2%）
       - 每个Armed周期只允许一次入场
    6. 止损：2%硬止损（框架层 + 指标层双重检测）
    7. 出场：跌破下轨或结构转弱或硬止损

    时间周期说明：
    - 基于2小时布林带判断市场状态
    - 使用30分钟K线进行精细化入场
    - 相比4h+1h版本，周期缩小一半，更适中的交易频率
    - 2h:30m = 4:1 的时间比例关系

    """

    INTERFACE_VERSION = 3

    # 基础设置
    timeframe = '30m'
    startup_candle_count: int = 1000  # 支持大均线周期

    # 交易时机设置
    process_only_new_candles = True

    # 使用exit信号
    use_exit_signal = True
    exit_profit_only = False
    ignore_roi_if_entry_signal = False

    # 可配置参数
    # 布林带参数（应用于2h数据）
    bb_period = IntParameter(10, 50, default=20, space="buy", optimize=True)
    bb_stdev = DecimalParameter(1.5, 3.0, default=2.0, space="buy", optimize=True)

    # 均线参数（30分钟K线级别，默认2000个30分钟=1000小时，可调整）
    # 如果要和原策略保持相同的时间跨度：原策略1000小时 = 新策略2000个30分钟
    ma_period = IntParameter(20, 3000, default=2000, space="buy", optimize=True)

    # 宽度阈值固定为5.5%
    BB_WIDTH_THRESHOLD = 0.025  # 5.5%
    # 结构转弱阈值（0.02 表示 2%）
    STRUCT_WEAK_PCT = 0.02

    # 仓位参数
    stake_ratio = DecimalParameter(0.1, 1.0, default=1.0, space="buy", optimize=True)

    # 全局止损：设置为2%的实际止损值
    stoploss = -0.05 # 2%止损

    # 不使用roi，由策略控制出场"""  """
    minimal_roi = {"0": 100}

    # 内部状态跟踪
    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.entry_price = None
        # 调试输出控制
        self.enable_debug_dump: bool = True
        self.debug_dump_rows: int = 300
        # 回测逐30分钟明细打印/导出
        self.enable_full_hourly_trace: bool = True
        self.full_trace_log_rows: int = 200
        # 交易记录跟踪
        self.trades_history: list = []  # 存储所有交易记录
        # Armed状态追踪：记录每次armed触发的2h周期起始时间
        self.armed_2h_start_hour = {}  # {pair: hour_of_day}
        self.full_trace_columns: list[str] = [
            # 30m基础数据
            'date', 'open', 'high', 'low', 'close', 'volume',
            # 均线数据
            'ma', 'is_above_ma',
            # 2h布林带数据
            'bb_upper_2h', 'bb_middle_2h', 'bb_lower_2h', 'bb_width_2h',
            # 实时条件判断
            'is_width_ok', 'is_breakout', 'is_below_lower', 'is_armed', 'armed_active',
            # 30m结构
            'structure_high', 'structure_low', 'is_new_structure', 'hlh_signal',
            # 入场信号
            'debug_entry_eval', 'enter_long',
            # 2h周期信息
            '2h_period_start'
        ]

    @informative('2h', ffill=True)
    def populate_indicators_2h(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        """
        计算2h布林带指标
        注意：数据会自动向前偏移1个2h周期，避免未来函数
        """
        # 基于2h收盘价计算布林带
        bollinger = qtpylib.bollinger_bands(
            dataframe['close'],
            window=self.bb_period.value,
            stds=self.bb_stdev.value
        )
        dataframe['bb_upper'] = bollinger['upper']
        dataframe['bb_middle'] = bollinger['mid']
        dataframe['bb_lower'] = bollinger['lower']

        # 宽度计算 (上轨-下轨)/中轨
        dataframe['bb_width'] = (
                (dataframe['bb_upper'] - dataframe['bb_lower']) / dataframe['bb_middle']
        )

        return dataframe

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        """填充30m指标，使用2h布林带数据"""
        # 2h布林带数据会自动通过@informative装饰器合并到dataframe
        # 字段名为：bb_upper_2h, bb_middle_2h, bb_lower_2h, bb_width_2h

        # 诊断：打印前20行2h数据，检查对齐情况
        if len(dataframe) > 0:
            logger.info("=" * 80)
            logger.info("2h数据对齐检查（前20行）:")
            for i in range(min(20, len(dataframe))):
                date = dataframe['date'].iloc[i]
                bb_mid = dataframe.get('bb_middle_2h', pd.Series([None] * len(dataframe))).iloc[i]
                logger.info(f"  {date} → bb_middle_2h={bb_mid}")
            logger.info("=" * 80)

        # 关键修复：先shift(1)再ffill
        # 原因：freqtrade的merge_asof会导致2h数据提前1个30分钟出现
        if 'bb_upper_2h' in dataframe.columns:
            dataframe['bb_upper_2h'] = dataframe['bb_upper_2h'].shift(1).ffill()
        if 'bb_middle_2h' in dataframe.columns:
            dataframe['bb_middle_2h'] = dataframe['bb_middle_2h'].shift(1).ffill()
        if 'bb_lower_2h' in dataframe.columns:
            dataframe['bb_lower_2h'] = dataframe['bb_lower_2h'].shift(1).ffill()
        if 'bb_width_2h' in dataframe.columns:
            dataframe['bb_width_2h'] = dataframe['bb_width_2h'].shift(1).ffill()

        # 计算当前30m K线所属的2h周期起始时间（用于结构合并）
        # 2h周期为：0-2, 2-4, 4-6, 6-8, ..., 22-24
        dataframe['2h_period_start'] = dataframe['date'].apply(
            lambda x: (x.hour // 2) * 2 if hasattr(x, 'hour') else 0
        )

        # 计算MA（基于30m收盘价，默认2000个30分钟=1000小时，可配置）
        dataframe['ma'] = ta.SMA(dataframe['close'], timeperiod=self.ma_period.value)
        
        # 均线条件：30m收盘价 > N个30分钟均线（趋势过滤器）
        dataframe['is_above_ma'] = (dataframe['close'] > dataframe['ma']).fillna(False)

        # 实时判断条件（使用2h布林带）
        # 缩口：2h宽度 <= 5.5%
        dataframe['is_width_ok'] = dataframe['bb_width_2h'] <= self.BB_WIDTH_THRESHOLD
        # 实时突破上轨：30m的high > 2h上轨（模拟盘中实时突破）
        dataframe['is_breakout'] = dataframe['high'] > dataframe['bb_upper_2h']
        # 跌破下轨：30m收盘价 <= 2h下轨
        dataframe['is_below_lower'] = dataframe['close'] <= dataframe['bb_lower_2h']

        # Armed触发条件：均线条件 AND 缩口 AND 突破上轨
        dataframe['is_armed'] = (
                dataframe['is_above_ma'] &
                dataframe['is_width_ok'] & 
                dataframe['is_breakout']
        )
        
        # 🔍 调试验证：打印关键统计
        ma_count = int(dataframe['is_above_ma'].sum())
        width_breakout = dataframe['is_width_ok'] & dataframe['is_breakout']
        width_breakout_count = int(width_breakout.sum())
        armed_count_check = int(dataframe['is_armed'].sum())
        filtered_by_ma_check = width_breakout & (~dataframe['is_above_ma'])
        filtered_count_check = int(filtered_by_ma_check.sum())
        
        logger.warning("=" * 80)
        logger.warning(f"🔍 [{metadata['pair']}] 均线过滤验证（周期={self.ma_period.value}个30分钟={self.ma_period.value/2:.0f}小时）:")
        logger.warning(f"  - 价格>均线: {ma_count} 次")
        logger.warning(f"  - 缩口+突破(无均线): {width_breakout_count} 次")
        logger.warning(f"  - 被均线过滤: {filtered_count_check} 次")
        logger.warning(f"  - Armed触发(有均线): {armed_count_check} 次")
        logger.warning(f"  - 过滤率: {filtered_count_check / width_breakout_count * 100 if width_breakout_count > 0 else 0:.1f}%")
        logger.warning("=" * 80)

        # 生成粘性 Armed 状态机：一旦Armed出现，持续到跌破下轨
        armed_active = pd.Series(False, index=dataframe.index)
        current_state = False
        armed_trigger_idx = None

        for i in range(len(dataframe)):
            is_armed = bool(dataframe['is_armed'].iloc[i]) if pd.notna(dataframe['is_armed'].iloc[i]) else False
            is_below = bool(dataframe['is_below_lower'].iloc[i]) if pd.notna(
                dataframe['is_below_lower'].iloc[i]) else False

            if is_below:
                if current_state:
                    logger.info(f"[{metadata['pair']}] Armed重置（跌破下轨）@ {dataframe['date'].iloc[i]}")
                current_state = False
                armed_trigger_idx = None
            elif is_armed and not current_state:
                current_state = True
                armed_trigger_idx = i
                _close = dataframe['close'].iloc[i]
                _ma = dataframe['ma'].iloc[i]
                _above_ma = dataframe['is_above_ma'].iloc[i]
                _width = dataframe['bb_width_2h'].iloc[i]
                _upper = dataframe['bb_upper_2h'].iloc[i]
                _high = dataframe['high'].iloc[i]
                logger.info(f"[{metadata['pair']}] Armed触发 @ {dataframe['date'].iloc[i]} (索引{i})")
                logger.info(f"  ✅ 收盘价={_close:.2f}, {self.ma_period.value}个30分钟均线={_ma:.2f}, 价格>均线={_above_ma}")
                logger.info(f"  ✅ 2h布林宽度={_width:.3%}, 最高价={_high:.2f}, 上轨={_upper:.2f}")

            armed_active.iloc[i] = current_state

        dataframe['armed_active'] = armed_active

        # 基于armed_active计算30m结构（从2h周期起始点开始）
        dataframe = self._calculate_30m_structure(dataframe, metadata)

        # 打印最新的布林带计算结果（2h数据）
        if len(dataframe) > 0:
            _last = dataframe.iloc[-1]
            _up = float(_last.get('bb_upper_2h', np.nan))
            _lo = float(_last.get('bb_lower_2h', np.nan))
            _mi = float(_last.get('bb_middle_2h', np.nan))
            _wd = float(_last.get('bb_width_2h', np.nan))
            logger.info("[BB_WIDTH_2H %s] (upper - lower) / middle", metadata.get('pair'))
            logger.info(
                "[BB_WIDTH_2H %s] upper=%.6f lower=%.6f middle=%.6f => width=%.6f (%.3f%%) [阈值=5.5%%]",
                metadata.get('pair'), _up, _lo, _mi, _wd, (_wd * 100.0 if np.isfinite(_wd) else float('nan'))
            )

        # 添加调试统计日志
        self._log_debug_stats(dataframe, metadata['pair'])

        # 在指标阶段也导出CSV
        if getattr(self, 'enable_debug_dump', False):
            try:
                logger.info("[CSV] Writing recent-window CSV for %s ...", metadata.get('pair'))
                self._dump_debug_trace(dataframe, metadata)
                if getattr(self, 'enable_full_hourly_trace', False):
                    self._dump_full_dataframe_trace(dataframe, metadata)
            except Exception:
                pass

        return dataframe

    def _calculate_30m_structure(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        """
        计算30m结构合并和HLH检测（从2h周期起始时间开始）
        
        逻辑与原策略完全相同，只是时间周期从4h+1h变为2h+30m
        """
        dataframe['structure_high'] = 0.0
        dataframe['structure_low'] = 0.0
        dataframe['hlh_signal'] = False
        dataframe['is_new_structure'] = False

        armed_start_idx = None
        armed_2h_start_hour = None
        structure_start_idx = None
        structure_list = []
        pending = None
        hlh_triggered = False
        entry_idx = None
        entry_price = None
        prev_struct_low = None
        armed_end_points = []

        def produce_structure(idx, high, low):
            """产出一根结构线并执行HLH检测"""
            nonlocal hlh_triggered, entry_idx, entry_price, prev_struct_low
            
            structure_list.append({
                'idx': idx,
                'high': high,
                'low': low,
                'time': dataframe['date'].iloc[idx] if 'date' in dataframe.columns else None
            })
            
            dataframe.loc[dataframe.index[idx], 'structure_high'] = high
            dataframe.loc[dataframe.index[idx], 'structure_low'] = low
            dataframe.loc[dataframe.index[idx], 'is_new_structure'] = True
            
            if len(structure_list) >= 2:
                prev_struct_low = structure_list[-2]['low']
            
            # HLH 检测
            if len(structure_list) >= 3 and not hlh_triggered:
                hlh_found = False
                hlh_window_start = 0
                
                for window_start in range(len(structure_list) - 2):
                    s1 = structure_list[window_start]
                    s2 = structure_list[window_start + 1]
                    s3 = structure_list[window_start + 2]
                    
                    if self._check_hlh_pattern(s1, s2, s3):
                        hlh_found = True
                        hlh_window_start = window_start
                        break
                
                if hlh_found:
                    dataframe.loc[dataframe.index[idx], 'hlh_signal'] = True
                    hlh_triggered = True
                    entry_idx = idx
                    entry_price = dataframe['close'].iloc[idx]
                    s1 = structure_list[hlh_window_start]
                    s2 = structure_list[hlh_window_start + 1]
                    s3 = structure_list[hlh_window_start + 2]
                    logger.info(
                        f"[30m结构] 检测到HLH @ 索引{idx}, "
                        f"结构线数={len(structure_list)}, "
                        f"HLH窗口=[{hlh_window_start},{hlh_window_start + 2}], "
                        f"s1=[{s1['high']:.2f},{s1['low']:.2f}], "
                        f"s2=[{s2['high']:.2f},{s2['low']:.2f}], "
                        f"s3=[{s3['high']:.2f},{s3['low']:.2f}], "
                        f"入场价={entry_price:.2f}"
                    )

        for i in range(len(dataframe)):
            is_armed_now = bool(dataframe['armed_active'].iloc[i]) if 'armed_active' in dataframe.columns else False

            if is_armed_now:
                if armed_start_idx is None:
                    armed_start_idx = i
                    hlh_triggered = False
                    entry_idx = None
                    entry_price = None
                    prev_struct_low = None
                    structure_list = []
                    pending = None

                    # 找到2h周期起始时间
                    current_2h_start = dataframe['2h_period_start'].iloc[i]
                    armed_2h_start_hour = current_2h_start

                    # 找到该2h周期的起始索引
                    structure_start_idx = i
                    for j in range(i, -1, -1):
                        if dataframe['2h_period_start'].iloc[j] == current_2h_start:
                            structure_start_idx = j
                        else:
                            break

                    logger.info(
                        f"[30m结构] Armed触发 @ 索引{i}, 2h周期起始={current_2h_start}h, 合并起始索引={structure_start_idx}")

                    # 初始化 pending
                    pending = {
                        'high': dataframe['high'].iloc[structure_start_idx],
                        'low': dataframe['low'].iloc[structure_start_idx],
                        'start_idx': structure_start_idx
                    }

                    # 处理中间K线
                    if structure_start_idx < i:
                        for j in range(structure_start_idx + 1, i + 1):
                            curr_high = dataframe['high'].iloc[j]
                            curr_low = dataframe['low'].iloc[j]
                            ph, pl = pending['high'], pending['low']
                            
                            prev_contains_curr = (ph >= curr_high and pl <= curr_low)
                            curr_contains_prev = (ph <= curr_high and pl >= curr_low)

                            if prev_contains_curr:
                                continue
                            elif curr_contains_prev:
                                pending = {'high': curr_high, 'low': curr_low, 'start_idx': j}
                                continue
                            else:
                                prev_idx = j - 1
                                produce_structure(prev_idx, ph, pl)
                                pending = {'high': curr_high, 'low': curr_low, 'start_idx': j}

                    logger.info(f"[30m结构] 初始化完成，索引{structure_start_idx}到{i}，已确认结构线={len(structure_list)}根")
                else:
                    # Armed持续
                    if pending is not None:
                        curr_high = dataframe['high'].iloc[i]
                        curr_low = dataframe['low'].iloc[i]
                        ph, pl = pending['high'], pending['low']

                        prev_contains_curr = (ph >= curr_high and pl <= curr_low)
                        curr_contains_prev = (ph <= curr_high and pl >= curr_low)

                        if prev_contains_curr:
                            pass
                        elif curr_contains_prev:
                            pending = {'high': curr_high, 'low': curr_low, 'start_idx': i}
                        else:
                            prev_idx = i - 1
                            produce_structure(prev_idx, ph, pl)
                            pending = {'high': curr_high, 'low': curr_low, 'start_idx': i}

                        # Armed周期结束检测
                        if entry_idx is not None and entry_price is not None:
                            armed_should_end = False
                            end_reason = None

                            # 条件1：跌破下轨
                            is_below = bool(dataframe['is_below_lower'].iloc[i]) if pd.notna(
                                dataframe['is_below_lower'].iloc[i]) else False
                            if is_below:
                                armed_should_end = True
                                end_reason = "跌破下轨"

                            # 条件2：硬止损-1%
                            current_low = dataframe['low'].iloc[i]
                            sl_level = entry_price * (1 - 0.01)
                            if current_low <= sl_level:
                                armed_should_end = True
                                end_reason = "硬止损-1%"

                            # 条件3：结构转弱
                            if prev_struct_low is not None and len(structure_list) > 0:
                                curr_struct_low = structure_list[-1]['low']
                                if curr_struct_low < prev_struct_low:
                                    drop_pct = (prev_struct_low - curr_struct_low) / prev_struct_low
                                    if drop_pct >= self.STRUCT_WEAK_PCT:
                                        armed_should_end = True
                                        end_reason = "结构转弱"

                            if armed_should_end:
                                if pending is not None and len(structure_list) > 0:
                                    last_struct = structure_list[-1]
                                    ph, pl = pending['high'], pending['low']
                                    lh, ll = last_struct['high'], last_struct['low']
                                    
                                    prev_contains_curr = (lh >= ph and ll <= pl)
                                    curr_contains_prev = (lh <= ph and ll >= pl)
                                    
                                    if not (prev_contains_curr or curr_contains_prev):
                                        produce_structure(i, ph, pl)
                                
                                logger.info(
                                    f"[Armed周期] 周期结束 @ 索引{i}, 原因={end_reason}, 入场价={entry_price:.2f}, 当前价={dataframe['close'].iloc[i]:.2f}")
                                armed_end_points.append((i, end_reason))
                                armed_start_idx = None
                                armed_2h_start_hour = None
                                structure_start_idx = None
                                structure_list = []
                                pending = None
                                hlh_triggered = False
                                entry_idx = None
                                entry_price = None
                                prev_struct_low = None
            else:
                # Armed失效
                if armed_start_idx is not None:
                    if pending is not None:
                        if len(structure_list) == 0:
                            produce_structure(i - 1, pending['high'], pending['low'])
                        else:
                            last_struct = structure_list[-1]
                            ph, pl = pending['high'], pending['low']
                            lh, ll = last_struct['high'], last_struct['low']
                            
                            prev_contains_curr = (lh >= ph and ll <= pl)
                            curr_contains_prev = (lh <= ph and ll >= pl)
                            
                            if not (prev_contains_curr or curr_contains_prev):
                                produce_structure(i - 1, ph, pl)
                    
                    logger.info(f"[30m结构] Armed失效 @ 索引{i}, 重置累积")
                    armed_start_idx = None
                    armed_2h_start_hour = None
                    structure_start_idx = None
                    structure_list = []
                    pending = None
                    hlh_triggered = False

        # 后处理：Armed周期结束点
        if armed_end_points:
            logger.info(f"[Armed周期] 共检测到{len(armed_end_points)}个结束点")
            first_end_idx, first_reason = armed_end_points[0]
            logger.info(f"[Armed周期] 从索引{first_end_idx}开始清理，原因={first_reason}")

            for j in range(first_end_idx + 1, len(dataframe)):
                is_new_armed = bool(dataframe['is_armed'].iloc[j]) if pd.notna(dataframe['is_armed'].iloc[j]) else False
                if is_new_armed:
                    logger.info(f"[Armed周期] 索引{j}检测到新周期开始，停止清空")
                    break
                if dataframe['armed_active'].iloc[j]:
                    dataframe.loc[dataframe.index[j], 'armed_active'] = False

        # 30m结构调试日志
        self._log_structure_stats(dataframe)
        return dataframe

    def _check_hlh_pattern(self, s1: dict, s2: dict, s3: dict) -> bool:
        """检查3根结构线是否形成HLH模式（做多信号）"""
        condition1 = s2['high'] < s1['high'] and s2['low'] < s1['low']
        condition2 = s2['high'] < s3['high'] and s2['low'] < s3['low']
        hlh_pattern = condition1 and condition2
        return hlh_pattern

    def _log_structure_stats(self, dataframe: DataFrame):
        """记录结构统计信息"""
        total_hlh = int(dataframe['hlh_signal'].sum())
        if total_hlh > 0:
            hlh_indices = dataframe.index[dataframe['hlh_signal']].tolist()
            logger.info("30m结构: 检测到 %d 个HLH信号，位置: %s", total_hlh, hlh_indices[-3:])
        else:
            logger.info("30m结构: 无HLH信号 - 总K线:%d", len(dataframe))

    def _log_debug_stats(self, dataframe: DataFrame, pair: str) -> None:
        """输出调试统计信息"""
        if len(dataframe) == 0:
            return

        above_ma_count = dataframe['is_above_ma'].sum() if 'is_above_ma' in dataframe.columns else 0
        width_ok_count = dataframe['is_width_ok'].sum() if 'is_width_ok' in dataframe.columns else 0
        breakout_count = dataframe['is_breakout'].sum() if 'is_breakout' in dataframe.columns else 0
        armed_count = dataframe['is_armed'].sum() if 'is_armed' in dataframe.columns else 0
        armed_active_count = dataframe['armed_active'].sum() if 'armed_active' in dataframe.columns else 0
        hlh_count = dataframe['hlh_signal'].sum() if 'hlh_signal' in dataframe.columns else 0

        entry_signals = 0
        if 'armed_active' in dataframe.columns and 'hlh_signal' in dataframe.columns:
            entry_signals = (dataframe['armed_active'] & dataframe['hlh_signal']).sum()

        latest = dataframe.iloc[-1]
        latest_width_2h = latest.get('bb_width_2h', 0)
        latest_close = latest.get('close', 0)
        latest_ma = latest.get('ma', 0)
        latest_above_ma = latest.get('is_above_ma', False)
        latest_upper_2h = latest.get('bb_upper_2h', 0)
        latest_lower_2h = latest.get('bb_lower_2h', 0)
        latest_armed = latest.get('armed_active', False)
        latest_hlh = latest.get('hlh_signal', False)

        width_and_breakout = dataframe['is_width_ok'] & dataframe['is_breakout']
        width_and_breakout_count = int(width_and_breakout.sum()) if 'is_width_ok' in dataframe.columns else 0
        
        filtered_by_ma = width_and_breakout & (~dataframe['is_above_ma'])
        filtered_count = int(filtered_by_ma.sum()) if 'is_above_ma' in dataframe.columns else 0

        logger.info("[%s] 调试统计 (总计 %d 根30m K线):", pair, len(dataframe))
        logger.info("  均线趋势条件统计:")
        logger.info("    - 收盘价>%d个30分钟均线(%.0f小时): %d 次", self.ma_period.value, self.ma_period.value/2, above_ma_count)
        logger.info("  2h布林带条件统计:")
        logger.info("    - 宽度<=5.5%% (缩口): %d 次", width_ok_count)
        logger.info("    - 实时突破上轨(high>上轨): %d 次", breakout_count)
        logger.info("    - 缩口+突破(无均线过滤): %d 次", width_and_breakout_count)
        logger.info("    - ⚠️ 被均线过滤掉: %d 次", filtered_count)
        logger.info("    - Armed触发(均线+缩口+突破): %d 次", armed_count)
        logger.info("    - Armed持续: %d 个30分钟", armed_active_count)
        logger.info("  30m结构统计:")
        logger.info("    - HLH信号: %d 次", hlh_count)
        logger.info("  最终入场信号: %d 次", entry_signals)
        logger.info("  最新状态:")
        logger.info("    - 30m收盘价: %.2f, %d个30分钟均线: %.2f, 在均线上方: %s", latest_close, self.ma_period.value, latest_ma, latest_above_ma)
        logger.info("    - 2h布林宽度: %.3f%%", latest_width_2h * 100)
        logger.info("    - 2h上轨: %.2f, 下轨: %.2f", latest_upper_2h, latest_lower_2h)
        logger.info("    - Armed: %s, HLH: %s", latest_armed, latest_hlh)

        if entry_signals > 0:
            entry_mask = dataframe['armed_active'] & dataframe['hlh_signal']
            entry_times = dataframe[entry_mask].index.tolist()[-5:]
            logger.info(f"  最近入场信号时间: {entry_times}")

        if armed_active_count > 0:
            armed_mask = dataframe['armed_active']
            armed_times = dataframe[armed_mask].index.tolist()[-3:]
            logger.info(f"  最近Armed持续时间: {armed_times}")

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        """入场信号"""
        armed_series = dataframe.get('armed_active', dataframe.get('is_armed', pd.Series(False, index=dataframe.index)))

        entry_conditions = (
                armed_series.astype(bool) &
                dataframe['hlh_signal'].astype(bool)
        )
        dataframe['debug_entry_eval'] = entry_conditions.astype(bool)

        dataframe.loc[entry_conditions, 'enter_long'] = 1

        total_entry_signals = int(entry_conditions.sum())
        armed_count = int(armed_series.sum())
        hlh_count = int(dataframe['hlh_signal'].sum())

        logger.info(f"[{metadata['pair']}] 入场信号分析:")
        logger.info(f"  - 总行数: {len(dataframe)}")
        logger.info(f"  - Armed状态次数: {armed_count}")
        logger.info(f"  - HLH信号次数: {hlh_count}")
        logger.info(f"  - 最终入场信号: {total_entry_signals}")

        if total_entry_signals > 0:
            entry_indices = dataframe[entry_conditions].index.tolist()
            logger.info(f"  - 入场信号时间: {entry_indices[-3:]}")

        if getattr(self, 'enable_debug_dump', False):
            try:
                self._dump_debug_trace(dataframe, metadata)
            except Exception as _:
                pass

        if getattr(self, 'enable_full_hourly_trace', False):
            try:
                self._dump_full_dataframe_trace(dataframe, metadata)
            except Exception as _:
                pass

        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        """出场信号（使用custom_exit）"""
        return dataframe

    def custom_stake_amount(self, pair: str, current_time: datetime, current_rate: float,
                            proposed_stake: float, min_stake: float | None, max_stake: float,
                            leverage: float, entry_tag: str | None, side: str,
                            **kwargs) -> float:
        """自定义仓位大小"""
        wallet_balance = self.wallets.get_total_stake_amount()
        stake_amount = wallet_balance * self.stake_ratio.value

        if min_stake is not None:
            stake_amount = max(stake_amount, min_stake)
        stake_amount = min(stake_amount, max_stake)

        logger.info(f"[{pair}] 入场仓位: {stake_amount:.2f} (账户比例: {self.stake_ratio.value:.1%})")
        return stake_amount

    def custom_exit(self, pair: str, trade: Trade, current_time: datetime,
                    current_rate: float, current_profit: float, **kwargs) -> str | bool | None:
        """自定义出场逻辑"""
        dataframe, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)

        if dataframe is None or len(dataframe) == 0:
            return None

        latest = dataframe.iloc[-1]

        if self.entry_price is None:
            self.entry_price = trade.open_rate

        exit_reason = None

        # 条件1：结构转弱
        if len(dataframe) >= 2:
            structure_lows = []
            for i in range(len(dataframe) - 1, -1, -1):
                sl = dataframe.iloc[i].get('structure_low', 0)
                if sl > 0 and not np.isnan(sl):
                    structure_lows.append(sl)
                    if len(structure_lows) == 2:
                        break
            
            if len(structure_lows) >= 2:
                curr_structure_low = structure_lows[0]
                prev_structure_low = structure_lows[1]
                
                low_drop_pct = (prev_structure_low - curr_structure_low) / prev_structure_low

                if curr_structure_low < prev_structure_low and low_drop_pct > self.STRUCT_WEAK_PCT:
                    profit_pct = (current_rate - self.entry_price) / self.entry_price * 100
                    low_diff = prev_structure_low - curr_structure_low
                    logger.info(f"[{pair}] 结构转弱:")
                    logger.info(f"  - 入场价格: {self.entry_price:.6f}")
                    logger.info(f"  - 出场价格: {current_rate:.6f}")
                    logger.info(f"  - 盈亏: {profit_pct:+.3f}%")
                    logger.info(
                        f"  - 当前结构低 {curr_structure_low:.6f} < 前结构低 {prev_structure_low:.6f} (差距: {low_diff:.2f}, 跌幅: {low_drop_pct:.2%})")
                    exit_reason = "structure_weak"

        # 条件2：跌破下轨
        if exit_reason is None and bool(latest.get('is_below_lower', False)):
            profit_pct = (current_rate - self.entry_price) / self.entry_price * 100
            lower_val = latest.get('bb_lower_2h', np.nan)
            close_val = latest.get('close', np.nan)
            logger.info(f"[{pair}] 跌破下轨（失势）:")
            logger.info(f"  - 入场价格: {self.entry_price:.6f}")
            logger.info(f"  - 出场价格: {current_rate:.6f}")
            logger.info(f"  - 盈亏: {profit_pct:+.3f}%")
            logger.info(
                f"  - 收盘价 {close_val:.6f} <= 2h下轨 {lower_val if isinstance(lower_val, float) else float('nan'):.6f}")
            exit_reason = "2h_below_lower"

        if exit_reason is not None:
            return exit_reason

        return None

    def confirm_trade_entry(self, pair: str, order_type: str, amount: float,
                            rate: float, time_in_force: str, current_time: datetime,
                            entry_tag: str | None, side: str, **kwargs) -> bool:
        """确认交易入场"""
        dataframe, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)

        if dataframe is None or len(dataframe) == 0:
            return False

        latest = dataframe.iloc[-1]

        armed_ok = bool(latest.get('armed_active', latest.get('is_armed', False)))
        hlh_ok = bool(latest.get('hlh_signal', False))
        if not (armed_ok and hlh_ok):
            logger.info(f"[{pair}] 入场确认失败: Armed={armed_ok}, HLH={hlh_ok}")
            return False

        logger.info(f"[{pair}] 入场确认成功:")
        logger.info(f"  - 2h布林宽度: {latest.get('bb_width_2h', np.nan):.3%}")
        logger.info(f"  - 30m收盘价: {latest.get('close', np.nan):.6f}")
        logger.info(
            f"  - 2h上轨: {latest.get('bb_upper_2h', np.nan):.6f}, 下轨: {latest.get('bb_lower_2h', np.nan):.6f}")
        logger.info(f"  - 30m HLH信号: {hlh_ok}")
        logger.info(f"  - 入场价格: {rate:.6f}")

        self.trades_history.append({
            'pair': pair,
            'entry_time': current_time,
            'entry_price': rate,
            'exit_time': None,
            'exit_price': None,
            'exit_reason': None,
            'profit_pct': None,
            'bb_width': latest.get('bb_width_2h', np.nan),
            'armed_active': latest.get('armed_active', False),
            'hlh_signal': latest.get('hlh_signal', False),
            'trade_id': len(self.trades_history)
        })

        return True

    def confirm_trade_exit(self, pair: str, trade: Trade, order_type: str, amount: float,
                           rate: float, time_in_force: str, exit_reason: str,
                           current_time: datetime, **kwargs) -> bool:
        """确认交易出场"""
        profit_ratio = trade.calc_profit_ratio(rate)
        logger.info(f"[{pair}] 出场确认: 原因={exit_reason}, 价格={rate:.6f}, 盈亏={profit_ratio:.3%}")

        for trade_record in reversed(self.trades_history):
            if trade_record['pair'] == pair and trade_record['exit_time'] is None:
                trade_record['exit_time'] = current_time
                trade_record['exit_price'] = rate
                trade_record['exit_reason'] = exit_reason
                trade_record['profit_pct'] = profit_ratio * 100
                trade_record['hold_hours'] = (current_time - trade_record['entry_time']).total_seconds() / 3600
                break

        return True

    def _dump_debug_trace(self, dataframe: DataFrame, metadata: dict) -> None:
        """导出调试CSV（最近N行）"""
        if dataframe is None or dataframe.empty:
            return
        rows = int(getattr(self, 'debug_dump_rows', 300))
        cols = [
            'date', 'open', 'high', 'low', 'close', 'volume',
            'ma', 'is_above_ma',
            'bb_upper_2h', 'bb_middle_2h', 'bb_lower_2h', 'bb_width_2h',
            'is_width_ok', 'is_breakout', 'is_below_lower', 'is_armed', 'armed_active',
            'structure_high', 'structure_low', 'is_new_structure', 'hlh_signal',
            'debug_entry_eval', 'enter_long', '2h_period_start'
        ]
        existing = [c for c in cols if c in dataframe.columns]
        if not existing:
            return
        out = dataframe.iloc[-rows:][existing].copy()

        if 'structure_high' in out.columns:
            out['structure_high'] = out['structure_high'].replace(0.0, '')
        if 'structure_low' in out.columns:
            out['structure_low'] = out['structure_low'].replace(0.0, '')

        if 'is_new_structure' in dataframe.columns:
            is_new_structure_values = dataframe.iloc[-rows:]['is_new_structure'].fillna(False).astype(bool)
            mask = ~is_new_structure_values
            if 'structure_high' in out.columns:
                out.loc[mask, 'structure_high'] = ''
            if 'structure_low' in out.columns:
                out.loc[mask, 'structure_low'] = ''

        out = self._apply_cn_headers(out)
        debug_dir = Path('user_data') / 'debug'
        debug_dir.mkdir(parents=True, exist_ok=True)
        safe_pair = str(metadata.get('pair', 'PAIR')).replace('/', '_')
        fname = debug_dir / f"Bollinger2h30m_{safe_pair}_{self.timeframe}.csv"
        
        try:
            out.to_csv(fname, index=False, encoding='utf-8-sig')
            logger.info("[CSV] Wrote recent-window CSV: %s (rows=%d, cols=%d)", fname, len(out), len(out.columns))
        except PermissionError as e:
            ts = datetime.now().strftime('%Y%m%d_%H%M%S')
            alt = debug_dir / f"Bollinger2h30m_{safe_pair}_{self.timeframe}_{ts}.csv"
            out.to_csv(alt, index=False, encoding='utf-8-sig')
            logger.warning("[CSV] Primary file locked, wrote fallback: %s (reason: %s)", alt, str(e))

    def _dump_full_dataframe_trace(self, dataframe: DataFrame, metadata: dict) -> None:
        """导出完整CSV"""
        if dataframe is None or dataframe.empty:
            return
        cols = getattr(self, 'full_trace_columns', [])
        cols = [c for c in cols if c in dataframe.columns]
        if not cols:
            return
        out = dataframe[cols].copy()

        if 'structure_high' in out.columns:
            out['structure_high'] = out['structure_high'].replace(0.0, '')
        if 'structure_low' in out.columns:
            out['structure_low'] = out['structure_low'].replace(0.0, '')

        if 'is_new_structure' in out.columns:
            mask = ~out['is_new_structure'].fillna(False).astype(bool)
            if 'structure_high' in out.columns:
                out.loc[mask, 'structure_high'] = ''
            if 'structure_low' in out.columns:
                out.loc[mask, 'structure_low'] = ''

        out = self._apply_cn_headers(out)
        debug_dir = Path('user_data') / 'debug'
        debug_dir.mkdir(parents=True, exist_ok=True)
        safe_pair = str(metadata.get('pair', 'PAIR')).replace('/', '_')
        fname = debug_dir / f"Bollinger2h30m_{safe_pair}_{self.timeframe}_full.csv"
        
        try:
            out.to_csv(fname, index=False, encoding='utf-8-sig')
            logger.info("[CSV] Wrote full CSV: %s (rows=%d, cols=%d)", fname, len(out), len(out.columns))
        except PermissionError as e:
            ts = datetime.now().strftime('%Y%m%d_%H%M%S')
            alt = debug_dir / f"Bollinger2h30m_{safe_pair}_{self.timeframe}_full_{ts}.csv"
            out.to_csv(alt, index=False, encoding='utf-8-sig')
            logger.warning("[CSV] Primary file locked, wrote fallback: %s (reason: %s)", alt, str(e))

        self._dump_trades_history(metadata)

    def _dump_trades_history(self, metadata: dict) -> None:
        """导出交易历史"""
        if not self.trades_history:
            logger.info("[TRADES] 没有交易记录需要导出")
            return

        trades_df = pd.DataFrame(self.trades_history)

        trades_df = trades_df.rename(columns={
            'pair': '交易对',
            'entry_time': '开仓时间',
            'entry_price': '开仓价格',
            'exit_time': '平仓时间',
            'exit_price': '平仓价格',
            'exit_reason': '平仓原因',
            'profit_pct': '盈亏百分比',
            'hold_hours': '持仓小时',
            'bb_width': '布林宽度',
            'armed_active': 'Armed状态',
            'hlh_signal': 'HLH信号',
            'trade_id': '交易ID'
        })

        debug_dir = Path('user_data') / 'debug'
        debug_dir.mkdir(parents=True, exist_ok=True)
        safe_pair = str(metadata.get('pair', 'ALL')).replace('/', '_')
        fname = debug_dir / f"trades_history_{safe_pair}_30m.csv"

        trades_df.to_csv(fname, index=False, encoding='utf-8-sig')
        logger.info("[TRADES] Exported %d trades to: %s", len(trades_df), fname)

        if len(trades_df) > 0:
            completed = trades_df[trades_df['平仓时间'].notna()]
            if len(completed) > 0:
                win_trades = len(completed[completed['盈亏百分比'] > 0])
                win_rate = win_trades / len(completed) * 100
                avg_profit = completed['盈亏百分比'].mean()
                logger.info("[TRADES] 统计: 总交易=%d, 已完成=%d, 胜率=%.2f%%, 平均盈亏=%.2f%%",
                            len(trades_df), len(completed), win_rate, avg_profit)

    def _apply_cn_headers(self, df: DataFrame) -> DataFrame:
        """中文表头映射"""
        mapping = {
            'date': '时间',
            'open': '开盘价',
            'high': '最高价',
            'low': '最低价',
            'close': '收盘价',
            'volume': '成交量',
            'ma': 'N个30分钟均线',
            'is_above_ma': '价格>均线',
            'bb_upper_2h': '2h布林上轨',
            'bb_middle_2h': '2h布林中轨',
            'bb_lower_2h': '2h布林下轨',
            'bb_width_2h': '2h布林宽度',
            'is_width_ok': '宽度缩口(<=5.5%)',
            'is_breakout': '实时突破上轨',
            'is_below_lower': '跌破下轨',
            'is_armed': 'Armed触发',
            'armed_active': 'Armed持续',
            'structure_high': '结构高',
            'structure_low': '结构低',
            'is_new_structure': '新结构线',
            'hlh_signal': 'HLH信号',
            'debug_entry_eval': '入场评估',
            'enter_long': '入场信号',
            '2h_period_start': '2h周期起始小时',
        }
        applicable = {k: v for k, v in mapping.items() if k in df.columns}
        return df.rename(columns=applicable)

