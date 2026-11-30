from __future__ import annotations

import asyncio
import json
import math
import re
import threading
import time
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Callable, Deque, Dict, Optional, Set, Tuple, TypeVar, Union

from mcdreforged.api.all import (
    CommandSource,
    GreedyText,
    Integer,
    Literal,
    PluginServerInterface,
    RColor,
    RStyle,
    RText,
    RTextBase,
)

from .config import (
    CONFIG_FILE_NAME,
    AnnouncementConfig,
    AutoSaveConfig,
    default_config_dict,
    normalize_announcement_text,
    parse_config,
    read_maintenance_line,
)
from .proxy_maintenance import ProxyMaintenanceError, request_maintenance


T = TypeVar("T")
MessagePayload = Union[str, RTextBase]

# 插件卸载后，挂起的周期协程须在该间隔内自行退出。
# MCDR 的 TaskDoneFuture.cancel() 不会传导到 asyncio 任务，长睡眠协程
# （预警等待最长可达 interval_minutes 分钟）会拖住 MCDR 的 AsyncTaskExecutor
# 排空流程，导致 MCDR 在「正在关闭 MCDR」处长时间无响应，因此统一采用
# 分段睡眠并在每段结束时检查卸载状态。
SHUTDOWN_POLL_INTERVAL_SECONDS = 1.0

# 上述「取消不传导」还带来一个副作用：MCDR 在 future_utils.copy_done_state 中
# 无条件对 TaskDoneFuture 调用 set_result / set_exception，只要该 future 已被取消，
# 协程正常结束时就会抛出 InvalidStateError: CANCELLED，并被 asyncio 记为
# 「Exception in callback ...」打印到控制台。由于取消既不能停止协程，又只会产生
# 这条异常，本插件一律不取消 schedule_task 返回的 future：流程的退出完全依赖
# generation 与取消标志，最长延迟一个 SHUTDOWN_POLL_INTERVAL_SECONDS。

# 桥接同步任务执行器的等待上限，防止 MCDR 停机竞态下 future 永不完成。
EXECUTOR_WAIT_TIMEOUT_SECONDS = 15.0

# 服务端在启动阶段（尚未输出 Done）退出时，连续达到该次数即视为启动失败并暂停拉起。
# 启动失败通常由配置错误或端口占用导致，反复拉起只会不断刷日志。
STARTUP_FAILURE_LIMIT = 2

# 自动拉起失败后的重试次数与间隔。服务端刚退出时端口可能尚未释放，
# server.start() 会因绑定失败而返回 False，短间隔重试可覆盖该窗口。
RESTART_START_ATTEMPTS = 3
RESTART_RETRY_INTERVAL_SECONDS = 5.0
RESTART_TITLE_FINAL_SECONDS = 10
APPOINTMENT_COUNTDOWN_SECONDS = 5 * 60
_RESTART_MESSAGE_OPTION = re.compile(r"(?:^|\s)--message(?=\s|$)")
_PLAYER_NAME = re.compile(r"[A-Za-z0-9_]{1,16}")

# 单次延后允许的最大时长，避免误输入把重启推到数月之后。
MAX_DELAY_SECONDS = 30 * 24 * 3600

# 预约流程折半播报的下限。剩余时间降到该值（且不低于预警时长）后停止重复播报，
# 交由正式的预警与倒计时流程接管，避免临近停止时刻时播报过密。
MIN_ANNOUNCE_REMAINING_SECONDS = 60

# 1.7.10 仅支持 § 颜色码，不支持 RGB / hex，此表将 RColor 映射为对应的 § 码。
# 以 RColor 的 name 作为键，兼容 RColor 不是 Enum 的 MCDR 版本。
LEGACY_COLOR_CODES: Dict[str, str] = {
    "black": "0",
    "dark_blue": "1",
    "dark_green": "2",
    "dark_aqua": "3",
    "dark_red": "4",
    "dark_purple": "5",
    "gold": "6",
    "gray": "7",
    "dark_gray": "8",
    "blue": "9",
    "green": "a",
    "aqua": "b",
    "red": "c",
    "light_purple": "d",
    "yellow": "e",
    "white": "f",
}

_DURATION_TOKEN = re.compile(
    r"(\d+)\s*(小时|时|h|分钟|分|m|秒|s)",
    re.IGNORECASE,
)

_DURATION_FACTORS: Dict[str, int] = {
    "小时": 3600,
    "时": 3600,
    "h": 3600,
    "分钟": 60,
    "分": 60,
    "m": 60,
    "秒": 1,
    "s": 1,
}

HELP_LINES: Tuple[str, ...] = (
    "===== AutoSaveRestart 使用说明 =====",
    "本插件支持自动保存、定时重启、崩溃守护、维护停服和循环公告。",
    "",
    "【保存】",
    "{root}                查看当前状态（保存排期、重启排期、崩溃守护）",
    "{root} run            立即执行一次保存流程：预警 → 静默等待 → 倒计时 → 保存",
    "{root} cancel         取消正在进行的保存或重启流程",
    "{root} set <分钟>      修改自动保存间隔并写回配置文件，最小 1 分钟",
    "",
    "【重启】",
    "{root} restart        开始逐秒重启倒计时，到点保存并重启 Minecraft",
    "{root} restart <时长> [--message 文字]  预约重启，最后至多 5 分钟每秒播报",
    "{root} interrupt      打断本次自动重启；若正在等待拉起，则取消本次拉起",
    "{root} delay <时长>    把下一次自动重启往后推，支持 30m、2h、90s、1h30m、1h30m15s",
    "{root} guard on       开启崩溃守护并清零崩溃计数",
    "{root} guard off      关闭崩溃守护，服务端停止后不再自动拉起",
    "{root} stop [时长] [理由]    正常停止 Minecraft，保留 MCDR 并暂停自动拉起",
    "{root} start          立即启动已停止的 Minecraft，启动完成后结束维护",
    "{root} shutdown       关闭崩溃守护并立即关服，之后不会自动拉起",
    "{root} shutdown <时长> 预约关服：先播报并按折半节奏提醒，到点后保存并关服",
    "",
    "【循环公告】",
    "{root} announce              查看循环公告",
    "{root} announce set <时长> <文字>  设置一条循环公告，例如 5s 欢迎加入服务器",
    "{root} announce off          关闭循环公告并保存配置",
    "",
    "【预约播报】",
    "restart、stop 与 shutdown 带上时长后不会立即执行，而是进入预约等待。",
    "长时预约重启或维护停服先发一条通知，可按剩余时间折半提醒，最后 5 分钟每秒播报。",
    "--message 可覆盖本次重启的聊天播报，{seconds} 会替换为剩余秒数。",
    "预约关服仍按原有预警与倒计时配置执行。",
    "预约期间仍按「保存间隔分钟」自动保存，避免长时间等待丢失进度。",
    "预约等待可用 cancel 或 interrupt 取消。",
    "",
    "【时长写法】",
    "单位可用 h 或 小时、m 或 分钟、s 或 秒；单独使用或任意组合均可。",
    "只写数字时按分钟计算，例如 delay 30 等同于 delay 30m。",
    "示例：restart 2h、restart 45m、restart 1h30m、shutdown 30m、delay 90s。",
    "",
    "【自动重启规则】",
    "崩溃守护开启时，服务端崩溃或控制台执行 stop 后会自动拉起。计划内重启不依赖守护开关。",
    "执行 !!autosave stop 后，请在 MCDR 控制台执行 !!autosave start 结束维护。shutdown 会关闭 Minecraft 和 MCDR。",
    "「崩溃统计窗口分钟」内异常退出达到「崩溃次数上限」时自动拉起暂停，需执行 guard on 恢复。",
    "服务端在启动阶段（未输出 Done）退出属于启动失败，连续 2 次后同样暂停拉起。",
    "未设置每日重启时刻且间隔为 0 时，delay 会从当前时刻起预约一次重启。",
    "",
    "【配置文件】",
    "config/autosave/config.json，配置项全部为中文，文件内「配置说明」逐项写明用途与取值范围。",
)


def parse_duration(text: str) -> Optional[int]:
    """
    解析「1h30m15s」「2小时」「90s」这类时长写法，返回秒数。

    支持的单位为 h/小时/时、m/分钟/分、s/秒，可单独使用也可任意组合；
    只写数字时按分钟计算。无法完整解析、时长为 0 或超过 MAX_DELAY_SECONDS
    时返回 None，由调用方给出格式提示。
    """
    if not isinstance(text, str):
        return None

    cleaned = text.strip()
    if not cleaned:
        return None

    for separator in ("，", ",", " ", "\u3000"):
        cleaned = cleaned.replace(separator, "")
    if not cleaned:
        return None

    if cleaned.isdigit():
        total = int(cleaned) * 60
        return total if 0 < total <= MAX_DELAY_SECONDS else None

    total = 0
    consumed = 0
    matched = False
    for match in _DURATION_TOKEN.finditer(cleaned):
        if match.start() != consumed:
            return None
        factor = _DURATION_FACTORS.get(match.group(2).lower())
        if factor is None:
            return None
        total += int(match.group(1)) * factor
        consumed = match.end()
        matched = True

    if not matched or consumed != len(cleaned):
        return None
    if total <= 0 or total > MAX_DELAY_SECONDS:
        return None
    return total


@dataclass(frozen=True)
class Broadcast:
    """
    一条发往全服的提示。

    统一保存文本、颜色与加粗状态，发送时按 broadcast_mode 渲染：
    say 模式拼接 § 码后执行原生 say 指令（1.7.10 / GTNH 兼容性最佳），
    tellraw 模式还原为 RText 交给 server.say()。
    """

    text: str
    color: Any = None
    bold: bool = False


class Phase(Enum):
    WAITING = "waiting"
    SCHEDULED = "scheduled"
    WARNING = "warning"
    SILENT_WAIT = "silent_wait"
    COUNTDOWN = "countdown"
    SAVING = "saving"
    RESTARTING = "restarting"


class FlowKind(Enum):
    """一次流程结束时的收尾动作：只保存、保存后重启，或保存后关闭服务端。"""

    SAVE = "save"
    RESTART = "restart"
    SHUTDOWN = "shutdown"
    MAINTENANCE = "maintenance"


class StopIntent(Enum):
    RESTART = "restart"
    SHUTDOWN = "shutdown"
    MAINTENANCE = "maintenance"


class AutoSaveManager:
    server: PluginServerInterface
    config: AutoSaveConfig

    def __init__(
        self,
        server: PluginServerInterface,
        config: AutoSaveConfig,
        *,
        maintenance_state: Tuple[bool, bool, bool, bool] = (False, False, False, False),
    ) -> None:
        self.server = server
        self.config = config
        self._lock: threading.RLock = threading.RLock()
        self._shutdown: bool = False
        self._generation: int = 0
        self._cycle_future: Optional[Future[Any]] = None
        self._executor_futures: Set[Future[Any]] = set()
        self._phase: Phase = Phase.WAITING
        self._flow_active: bool = False
        self._flow_kind: FlowKind = FlowKind.SAVE
        self._countdown_remaining: int = 0
        self._next_auto_save_at: Optional[float] = None
        self._next_restart_at: Optional[float] = None
        self._current_flow_save_at: Optional[float] = None
        self._cancel_reason: Optional[str] = None
        self._cancel_requested: bool = False

        # 崩溃守护相关状态。_guard_enabled 为运行期开关，加载时取自配置；
        # guard off / shutdown 只改运行期值，重新加载插件后恢复配置值。
        self._guard_enabled: bool = config.restart.guard
        self._guard_halted: bool = False
        self._startup_done: bool = False
        self._startup_failures: int = 0
        self._crash_times: Deque[float] = deque()
        self._last_return_code: Optional[int] = None
        self._awaiting_startup: bool = False
        self._pending_stop: Optional[StopIntent] = None
        self._restart_title_generation: Optional[int] = None
        self._online_players: Dict[str, str] = {}
        self._restart_title_players: Set[str] = set()

        # 拉起与公告各有失效标记，与保存和重启倒计时互不影响。
        self._restart_generation = 0
        self._restart_deadline: Optional[float] = None
        self._announcement_generation = 0
        (
            self._maintenance, self._maintenance_starting,
            stopping_for_maintenance, self._maintenance_start_queued,
        ) = maintenance_state
        if stopping_for_maintenance:
            self._pending_stop = StopIntent.MAINTENANCE

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def _compute_next_restart_at(self, now: float, *, skip_through: Optional[float] = None) -> Optional[float]:
        restart = self.config.restart
        if not restart.timed_restart_enabled:
            return None
        base = now
        if restart.daily_at is not None and skip_through is not None:
            # 取消每日重启时，即使尚未到点，也要跳过已取消的日期。
            base = max(now, skip_through + 1)
        local_time = datetime.now() + timedelta(seconds=base - now)
        return base + restart.seconds_until_next(local_time)

    def maintenance_state(self) -> Tuple[bool, bool, bool, bool]:
        with self._lock:
            return (
                self._maintenance, self._maintenance_starting,
                self._pending_stop is StopIntent.MAINTENANCE, self._maintenance_start_queued,
            )

    def start(self) -> None:
        self._register_commands()
        if self.server.is_server_startup():
            self.handle_server_startup(clear_proxy=False)
        else:
            with self._lock:
                self._awaiting_startup = True
            self._apply_exit_flag()
        self.server.logger.info(
            "AutoSaveRestart loaded: interval=%d min, warning=%d s, "
            "countdown=%d s, guard=%s, restart_interval=%d min, "
            "daily_restart=%s, broadcast=%s, save_command=%r",
            self.config.interval_minutes,
            self.config.warning_seconds,
            self.config.countdown_seconds,
            self._guard_enabled,
            self.config.restart.interval_minutes,
            self.config.restart.to_dict()["每日重启时刻"],
            self.config.broadcast_mode,
            self.config.save_command,
        )

    def shutdown(self) -> None:
        with self._lock:
            if self._shutdown:
                return

            self._shutdown = True
            self._generation += 1
            self._cycle_future = None
            executor_futures = tuple(self._executor_futures)
            self._executor_futures.clear()
            self._flow_active = False
            self._countdown_remaining = 0
            self._next_auto_save_at = None
            self._next_restart_at = None
            self._current_flow_save_at = None
            self._cancel_reason = None
            self._cancel_requested = True
            self._cancel_guard_restart_locked()
            self._announcement_generation += 1

        # 周期协程不取消：取消不会停止协程，反而会让它在正常结束时触发
        # InvalidStateError，协程自身会在一个轮询间隔内检测到卸载标志后退出。
        # 仅取消本插件持有的桥接 future，立即唤醒正在等待的协程。
        for future in executor_futures:
            future.cancel()

        self.server.logger.info(
            "AutoSaveRestart unloaded; pending coroutines will exit shortly"
        )

    def _apply_exit_flag(self) -> None:
        """
        让 MCDR 在服务端退出后保持运行。

        MCDR 每次启动服务端后都会把 EXIT_AFTER_STOP 重新置位，因此该标志
        必须在每次服务端启动时重设，只在插件加载时设置一次会在第一次重启后失效。
        """
        setter = getattr(self.server, "set_exit_after_stop_flag", None)
        if setter is None:
            if self._guard_enabled:
                self.server.logger.warning(
                    "Current MCDR has no set_exit_after_stop_flag; "
                    "MCDR will exit together with the server, "
                    "auto restart requires an outer restart loop"
                )
            return
        with self._lock:
            keep_alive = (
                self._guard_enabled or self._maintenance
                or self._pending_stop is StopIntent.RESTART
            )
        setter(not keep_alive)

    # ------------------------------------------------------------------
    # MCDR 事件
    # ------------------------------------------------------------------

    def online_players(self) -> Tuple[str, ...]:
        with self._lock:
            return tuple(self._online_players.values())

    def handle_player_joined(self, player: str) -> None:
        if _PLAYER_NAME.fullmatch(player) is None:
            return
        with self._lock:
            if not self._shutdown:
                self._online_players[player.lower()] = player

    def handle_player_left(self, player: str) -> None:
        with self._lock:
            key = player.lower()
            self._online_players.pop(key, None)
            self._restart_title_players.discard(key)

    def handle_server_start(self) -> None:
        with self._lock:
            if self._shutdown:
                return
            self._startup_done = False
            self._awaiting_startup = True
            self._pending_stop = None
            self._announcement_generation += 1
        self._apply_exit_flag()

    def handle_server_startup(self, *, clear_proxy: bool = True) -> None:
        now = time.monotonic()
        with self._lock:
            if self._shutdown:
                return
            self._startup_done = True
            self._startup_failures = 0
            if self._maintenance_starting:
                self._maintenance = self._maintenance_starting = False
            if not self._maintenance:
                self._next_auto_save_at = now + self.config.interval_seconds
                self._next_restart_at = self._compute_next_restart_at(now)
                self._awaiting_startup = False
                if not self._flow_active:
                    self._schedule_auto_cycle_locked()
                self._refresh_announcement_locked()
            if clear_proxy and not self._maintenance and self._proxy_clear_safe_locked():
                self._clear_proxy_maintenance_locked()
        self._apply_exit_flag()

    def handle_server_stop(self, return_code: int) -> None:
        now = time.monotonic()
        with self._lock:
            if self._shutdown:
                return

            self._last_return_code = return_code
            self._online_players.clear()
            self._restart_title_players.clear()
            self._restart_title_generation = None
            stop_intent = self._pending_stop
            self._pending_stop = None
            self._announcement_generation += 1
            started = self._startup_done
            self._startup_done = False
            self._abort_flow_locked()
            self._next_auto_save_at = None
            self._next_restart_at = None
            self._awaiting_startup = True

            if self._maintenance:
                self._maintenance_starting = self._maintenance_start_queued
                self._maintenance_start_queued = False
                self.server.logger.info("Maintenance hold: Minecraft stopped (code=%s)", return_code)
                if self._maintenance_starting:
                    task = self.server.schedule_task(lambda: self._start_now(None))
                    task.add_done_callback(self._on_cycle_done)
                return

            if stop_intent is StopIntent.SHUTDOWN:
                return
            if stop_intent is StopIntent.RESTART:
                self._schedule_guard_restart_locked(self.config.restart.delay_seconds, deliberate=True)
                return

            if not self._guard_enabled:
                self.server.logger.info(
                    "Server stopped (code=%s); crash guard is off, "
                    "no restart will be scheduled",
                    return_code,
                )
                return

            if self._guard_halted:
                self.server.logger.warning(
                    "Server stopped (code=%s); crash guard is paused, "
                    "run guard on to resume",
                    return_code,
                )
                return

            if self._record_exit_locked(started, return_code, now):
                return

            self._schedule_guard_restart_locked(self.config.restart.delay_seconds)

    def _record_exit_locked(
        self,
        started: bool,
        return_code: int,
        now: float,
    ) -> bool:
        """
        记录一次退出并判断是否达到暂停阈值，返回 True 表示已暂停拉起。

        未进入 Done 的退出按启动失败计数；进入 Done 后的非 0 退出按崩溃计数，
        正常 stop（返回码 0）只重启不计数。
        """
        if not started:
            self._startup_failures += 1
            if self._startup_failures >= STARTUP_FAILURE_LIMIT:
                self._guard_halted = True
                self.server.logger.error(
                    "Server exited during startup %d times; "
                    "auto restart paused",
                    self._startup_failures,
                )
                return True
            self.server.logger.warning(
                "Server exited during startup (attempt %d/%d)",
                self._startup_failures,
                STARTUP_FAILURE_LIMIT,
            )
            return False

        if return_code != 0:
            self._crash_times.append(now)

        window = self.config.restart.crash_window_seconds
        while self._crash_times and now - self._crash_times[0] > window:
            self._crash_times.popleft()

        limit = self.config.restart.crash_limit
        if limit > 0 and len(self._crash_times) >= limit:
            self._guard_halted = True
            self.server.logger.error(
                "Server crashed %d times within %d minutes; "
                "auto restart paused",
                len(self._crash_times),
                self.config.restart.crash_window_minutes,
            )
            return True

        return False

    def _cancel_guard_restart_locked(self) -> None:
        self._restart_generation += 1
        self._restart_deadline = None

    def _schedule_guard_restart_locked(self, delay_seconds: int, *, deliberate: bool = False) -> None:
        self._restart_generation += 1
        deadline = time.monotonic() + delay_seconds
        self._restart_deadline = deadline
        future = self.server.schedule_task(
            self._guard_restart_worker(self._restart_generation, deadline, deliberate)
        )
        future.add_done_callback(self._on_cycle_done)

    async def _guard_restart_worker(self, generation: int, deadline: float, deliberate: bool) -> None:
        def active() -> bool:
            with self._lock:
                return (
                    not self._shutdown and not self._maintenance
                    and generation == self._restart_generation
                    and (deliberate or (self._guard_enabled and not self._guard_halted))
                )

        def try_start() -> Optional[bool]:
            # 与维护及手动启动使用同一同步执行器，检查和启动之间不会插入这些指令。
            if not active() or self.server.is_server_running():
                return None
            return self.server.start()

        try:
            for attempt in range(1, RESTART_START_ATTEMPTS + 1):
                if not await self._wait_until(deadline, active):
                    return
                started = await self._run_on_executor(try_start)
                if started is None:
                    return
                if started:
                    self.server.logger.info("Minecraft restart started (attempt %d)", attempt)
                    return
                deadline = time.monotonic() + RESTART_RETRY_INTERVAL_SECONDS
                with self._lock:
                    if generation == self._restart_generation:
                        self._restart_deadline = deadline
            self.server.logger.error("Minecraft restart failed after %d attempts", RESTART_START_ATTEMPTS)
        finally:
            with self._lock:
                if generation == self._restart_generation:
                    self._restart_deadline = None

    @staticmethod
    async def _wait_until(deadline: float, active: Callable[[], bool]) -> bool:
        while active():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            await asyncio.sleep(min(remaining, SHUTDOWN_POLL_INTERVAL_SECONDS))
        return False

    # ------------------------------------------------------------------
    # 指令注册
    # ------------------------------------------------------------------

    def _register_commands(self) -> None:
        command_names = (
            self.config.command_root,
            *self.config.command_aliases,
        )
        for command_name in command_names:
            self.server.register_command(
                self._build_command_tree(command_name)
            )

        self.server.register_help_message(
            self.config.command_root,
            self._styled_text(
                self.config.messages.help,
                RColor.aqua,
            ),
            permission=self.config.permission_level,
        )

    def _build_command_tree(self, command_name: str) -> Literal:
        root = Literal(command_name).requires(
            self._has_permission,
            self._permission_denied_message,
        )
        root.runs(self._command_status)
        root.then(Literal("help").runs(self._command_help))
        root.then(Literal("run").runs(self._command_run))
        root.then(
            Literal("restart")
            .runs(self._command_restart)
            .then(GreedyText("duration").runs(self._command_restart))
        )
        root.then(Literal("cancel").runs(self._command_cancel))
        root.then(Literal("interrupt").runs(self._command_interrupt))
        root.then(
            Literal("delay").then(
                GreedyText("duration").runs(self._command_delay)
            )
        )
        root.then(
            Literal("set").then(
                Integer("minutes")
                .at_min(1)
                .runs(self._command_set_interval)
            )
        )
        root.then(
            Literal("guard")
            .then(Literal("on").runs(self._command_guard_on))
            .then(Literal("off").runs(self._command_guard_off))
        )
        for stop_name in ("stop", "maintenance"):
            root.then(Literal(stop_name).runs(self._command_maintenance)
                      .then(GreedyText("reason").runs(self._command_maintenance)))
        root.then(Literal("start").runs(self._command_start))
        root.then(
            Literal("announce")
            .runs(self._command_announce_status)
            .then(Literal("set").then(GreedyText("announcement").runs(self._command_announce_set)))
            .then(Literal("off").runs(self._command_announce_off))
        )
        root.then(
            Literal("shutdown")
            .runs(self._command_shutdown)
            .then(GreedyText("duration").runs(self._command_shutdown))
        )
        return root

    def _has_permission(self, source: CommandSource) -> bool:
        return source.has_permission(self.config.permission_level)

    def _permission_denied_message(
        self,
        source: CommandSource,
    ) -> MessagePayload:
        del source
        return self._styled_text(
            self.config.messages.permission_denied,
            RColor.red,
        )

    # ------------------------------------------------------------------
    # 状态与帮助
    # ------------------------------------------------------------------

    def _command_status(self, source: CommandSource) -> None:
        with self._lock:
            phase = self._phase
            flow_active = self._flow_active
            flow_kind = self._flow_kind
            countdown_remaining = self._countdown_remaining
            next_auto_save_at = self._next_auto_save_at
            next_restart_at = self._next_restart_at
            current_flow_save_at = self._current_flow_save_at
            guard_enabled = self._guard_enabled
            guard_halted = self._guard_halted
            crash_count = len(self._crash_times)
            last_return_code = self._last_return_code
            restart_deadline = self._restart_deadline
            restart_pending = restart_deadline is not None
            maintenance = self._maintenance
            maintenance_starting = self._maintenance_starting
            stopping_for_maintenance = self._pending_stop is StopIntent.MAINTENANCE

        if maintenance:
            if maintenance_starting:
                detail = "正在启动 Minecraft，等待启动完成。"
            elif stopping_for_maintenance or self.server.is_server_running():
                detail = "正在等待 Minecraft 停止。"
            else:
                detail = f"Minecraft 已停止。请在 MCDR 控制台执行 {self.config.command_root} start 启动。"
            source.reply(self._styled_text("【维护停服】" + detail, RColor.gold))
            return

        source.reply(
            self._styled_text(
                self._format_message(
                    self.config.messages.status_header,
                    phase=self._phase_text(phase),
                ),
                RColor.aqua,
                bold=True,
            )
        )

        if flow_active and phase is Phase.SCHEDULED:
            remaining = self._remaining_text(current_flow_save_at)
            source.reply(
                self._styled_text(
                    self._format_message(
                        self.config.messages.status_scheduled,
                        action=self._flow_action_text(flow_kind),
                        remaining=remaining,
                    ),
                    RColor.gold,
                )
            )
            source.reply(
                self._styled_text(
                    self.config.messages.status_next_after_flow,
                    RColor.gray,
                )
            )
        elif flow_active:
            remaining = self._remaining_text(current_flow_save_at)
            source.reply(
                self._styled_text(
                    self._format_message(
                        self.config.messages.status_current_flow,
                        remaining=remaining,
                    ),
                    RColor.gold,
                )
            )
            source.reply(
                self._styled_text(
                    self.config.messages.status_next_after_flow,
                    RColor.gray,
                )
            )
        else:
            source.reply(
                self._styled_text(
                    self._format_message(
                        self.config.messages.status_next,
                        remaining=self._remaining_text(next_auto_save_at),
                    ),
                    RColor.yellow,
                )
            )

        if next_restart_at is not None:
            source.reply(
                self._styled_text(
                    self._format_message(
                        self.config.messages.status_restart_next,
                        remaining=self._remaining_text(next_restart_at),
                    ),
                    RColor.yellow,
                )
            )
        elif restart_pending:
            source.reply(
                self._styled_text(
                    self._format_message(
                        self.config.messages.status_restart_next,
                        remaining=self._remaining_text(restart_deadline),
                    ),
                    RColor.red,
                )
            )
        else:
            source.reply(
                self._styled_text(
                    self.config.messages.status_restart_disabled,
                    RColor.gray,
                )
            )

        if guard_halted:
            guard_message = self.config.messages.status_guard_halted
            guard_color = RColor.red
        elif guard_enabled:
            guard_message = self.config.messages.status_guard_on
            guard_color = RColor.green
        else:
            guard_message = self.config.messages.status_guard_off
            guard_color = RColor.gray
        source.reply(
            self._styled_text(guard_message, guard_color, bold=guard_halted)
        )

        source.reply(
            self._styled_text(
                self._format_message(
                    self.config.messages.status_crash,
                    window=self.config.restart.crash_window_minutes,
                    count=crash_count,
                ),
                RColor.gray,
            )
        )

        if last_return_code is not None:
            source.reply(
                self._styled_text(
                    self._format_message(
                        self.config.messages.status_last_exit,
                        code=last_return_code,
                    ),
                    RColor.gray,
                )
            )

        if phase is Phase.COUNTDOWN:
            source.reply(
                self._styled_text(
                    self._format_message(
                        self.config.messages.status_countdown,
                        seconds=countdown_remaining,
                    ),
                    RColor.red,
                    bold=True,
                )
            )
        else:
            source.reply(
                self._styled_text(
                    self.config.messages.status_not_countdown,
                    RColor.gray,
                )
            )

    def _command_help(self, source: CommandSource) -> None:
        root = self.config.command_root
        for line in HELP_LINES:
            text = line.replace("{root}", root)
            if text:
                source.reply(self._styled_text(text, RColor.aqua))
            else:
                source.reply("")

    # ------------------------------------------------------------------
    # 保存与重启流程
    # ------------------------------------------------------------------

    def _command_run(self, source: CommandSource) -> None:
        self._start_manual_flow(source, FlowKind.SAVE)

    def _command_restart(
        self,
        source: CommandSource,
        context: Optional[Dict[str, Any]] = None,
    ) -> None:
        args = (context or {}).get("duration", "")
        option = _RESTART_MESSAGE_OPTION.search(args) if isinstance(args, str) else None
        custom_message = None
        if option is not None:
            custom_message = normalize_announcement_text(args[option.end():])
            if not custom_message:
                source.reply(self._styled_text("请输入 --message 后的播报文字。", RColor.red))
                return
            duration = args[:option.start()].strip()
            context = {"duration": duration} if duration else None

        delay_seconds = self._resolve_delay_seconds(source, context)
        if delay_seconds is None:
            return
        self._start_manual_flow(source, FlowKind.RESTART, delay_seconds, custom_message=custom_message)

    def _resolve_delay_seconds(
        self,
        source: CommandSource,
        context: Optional[Dict[str, Any]],
    ) -> Optional[int]:
        """
        从指令上下文读取可选的时长参数。

        返回 0 表示未提供时长，调用方按立即执行处理；返回 None 表示时长
        写法非法，且已向执行者回复格式提示。
        """
        if not isinstance(context, dict):
            return 0

        text = context.get("duration")
        if text is None:
            return 0

        seconds = parse_duration(text) if isinstance(text, str) else None
        if seconds is None:
            source.reply(
                self._styled_text(
                    self._format_message(
                        self.config.messages.delay_invalid,
                        text=str(text),
                    ),
                    RColor.red,
                )
            )
            return None
        return seconds

    def _start_manual_flow(
        self,
        source: CommandSource,
        kind: FlowKind,
        delay_seconds: int = 0,
        *,
        custom_message: Optional[str] = None,
    ) -> None:
        if not self.server.is_server_running():
            message = (
                self.config.messages.manual_server_offline
                if kind is FlowKind.SAVE
                else self.config.messages.server_offline
            )
            source.reply(self._styled_text(message, RColor.red))
            return

        with self._lock:
            if self._shutdown:
                return
            if self._maintenance:
                source.reply(self._styled_text("维护停服期间无法开始此流程。", RColor.red))
                return
            if self._pending_stop is not None:
                source.reply(self._styled_text("Minecraft 正在停服，无法开始新流程。", RColor.yellow))
                return
            if self._flow_active:
                source.reply(
                    self._styled_text(
                        self.config.messages.already_running,
                        RColor.yellow,
                    )
                )
                return

            # 递增 generation 即可让原周期协程在下一个检查点退出，无需取消 future。
            self._generation += 1
            generation = self._generation
            self._flow_active = True
            self._flow_kind = kind
            self._countdown_remaining = 0
            self._next_auto_save_at = None
            self._cancel_reason = None
            self._cancel_requested = False

            now = time.monotonic()
            if delay_seconds > 0:
                # 预约等待期间占用流程，重启与关服各自执行对应的播报策略。
                self._phase = Phase.SCHEDULED
                deadline = now + delay_seconds
                self._current_flow_save_at = deadline
                future = self.server.schedule_task(
                    self._delayed_manual_cycle(
                        generation, kind, delay_seconds, deadline, self._actor_name(source), custom_message, source,
                    )
                )
            else:
                self._phase = Phase.WARNING
                self._current_flow_save_at = (
                    now + self.config.warning_seconds
                )
                future = self.server.schedule_task(
                    self._run_save_flow(
                        generation, kind, deadline=self._current_flow_save_at, custom_message=custom_message,
                    )
                )
            self._cycle_future = future
            future.add_done_callback(self._on_cycle_done)

        if delay_seconds > 0:
            remaining = self._format_duration(delay_seconds)
            if kind is FlowKind.RESTART:
                notice = (
                    "最后 5 分钟逐秒播报。" if delay_seconds > APPOINTMENT_COUNTDOWN_SECONDS
                    else "从现在开始逐秒播报。"
                )
                message = self._format_message(
                    self.config.messages.schedule_restart_confirmed, remaining=remaining, countdown_notice=notice,
                )
            elif kind is FlowKind.MAINTENANCE:
                notice = "最后 5 分钟逐秒播报。" if delay_seconds > APPOINTMENT_COUNTDOWN_SECONDS else "从现在开始逐秒播报。"
                message = f"已预约 {remaining} 后维护停服。{notice}"
            else:
                message = self._format_message(
                    self.config.messages.schedule_confirmed, action=self._flow_action_text(kind), remaining=remaining,
                )
            source.reply(self._styled_text(message, RColor.green, bold=True))
            return

        source.reply(
            self._styled_text(
                self._manual_started_message(kind),
                RColor.aqua,
            )
        )

    def _manual_started_message(self, kind: FlowKind) -> str:
        messages = self.config.messages
        if kind is FlowKind.SAVE:
            return messages.manual_started
        if kind is FlowKind.SHUTDOWN:
            return messages.manual_shutdown_started
        return messages.manual_restart_started

    @staticmethod
    def _flow_action_text(kind: FlowKind) -> str:
        return {FlowKind.SHUTDOWN: "关服", FlowKind.MAINTENANCE: "维护停服"}.get(kind, "重启")

    def _cancelled_template(self, kind: FlowKind) -> str:
        """按流程类型选择取消播报文案，避免重启被取消时提示「保存已取消」。"""
        messages = self.config.messages
        if kind is FlowKind.SHUTDOWN:
            return messages.shutdown_cancelled
        if kind is FlowKind.MAINTENANCE:
            return "【维护停服】本次维护停服已取消：{reason}"
        if kind is FlowKind.RESTART:
            return messages.restart_cancelled
        return messages.cancelled

    def _command_cancel(self, source: CommandSource) -> None:
        actor = self._actor_name(source)
        reason = self._format_message(
            self.config.messages.cancel_reason_admin,
            actor=actor,
        )
        self._cancel_active_flow(source, reason)

    def _command_interrupt(self, source: CommandSource) -> None:
        actor = self._actor_name(source)
        reason = self._format_message(
            self.config.messages.interrupt_reason_admin,
            actor=actor,
        )

        acted = False
        with self._lock:
            if self._shutdown:
                return

            if self._flow_active and self._flow_kind is not FlowKind.SAVE:
                self._cancel_reason = reason
                self._cancel_requested = True
                acted = True
            elif (
                not self._flow_active
                and self._flow_kind is not FlowKind.SAVE
                and self._cycle_future is not None
            ):
                # 重启还停留在等待阶段，直接作废本次排期并顺延到下一个周期。
                self._generation += 1
                self._cycle_future = None
                now = time.monotonic()
                self._next_restart_at = self._compute_next_restart_at(now, skip_through=self._next_restart_at)
                if self._next_auto_save_at is None:
                    self._next_auto_save_at = (
                        now + self.config.interval_seconds
                    )
                self._schedule_auto_cycle_locked()
                acted = True

            if self._restart_deadline is not None:
                self._cancel_guard_restart_locked()
                acted = True

        if not acted:
            source.reply(
                self._styled_text(
                    self.config.messages.interrupt_none,
                    RColor.yellow,
                )
            )
            return

        source.reply(
            self._styled_text(
                self._format_message(
                    self.config.messages.interrupt_done,
                    reason=reason,
                ),
                RColor.red,
                bold=True,
            )
        )

    def _cancel_active_flow(
        self,
        source: CommandSource,
        reason: Optional[str],
    ) -> None:
        with self._lock:
            if self._shutdown:
                return

            future = self._cycle_future
            if future is None or future.done():
                source.reply(
                    self._styled_text(
                        self.config.messages.cancel_not_available,
                        RColor.yellow,
                    )
                )
                return

            # 预约等待阶段的 _flow_active 仍为 False，因此这里只认 future 是否存在，
            # 否则在等待期执行 cancel 会被误判成「没有可取消的流程」。
            self._cancel_reason = reason
            self._cancel_requested = True

        # 不取消 future：取消无法停止协程，只会在协程正常结束时让 MCDR 抛出
        # InvalidStateError。协程会在一个轮询间隔内看到取消标志并收尾。

        source.reply(
            self._styled_text(
                self.config.messages.cancel_confirmed,
                RColor.yellow,
            )
        )

    def _command_delay(
        self,
        source: CommandSource,
        context: Dict[str, Any],
    ) -> None:
        text = context.get("duration")
        seconds = parse_duration(text) if isinstance(text, str) else None
        if seconds is None:
            source.reply(
                self._styled_text(
                    self._format_message(
                        self.config.messages.delay_invalid,
                        text=str(text or ""),
                    ),
                    RColor.red,
                )
            )
            return

        with self._lock:
            if self._shutdown:
                return

            now = time.monotonic()
            if self._next_restart_at is None:
                # 未启用定时重启时，把本次延后视为预约一次重启。
                self._next_restart_at = now + seconds
            else:
                self._next_restart_at += seconds
            remaining = self._next_restart_at - now

            if self._flow_active and self._flow_kind is not FlowKind.SAVE:
                # 流程已开始，静默取消当前流程，由流程收尾按新的重启时间重排。
                self._cancel_requested = True
                self._cancel_reason = None
            elif not self._flow_active:
                self._schedule_auto_cycle_locked()

        source.reply(
            self._styled_text(
                self._format_message(
                    self.config.messages.delay_done,
                    duration=self._format_duration(seconds),
                    remaining=self._format_duration(
                        max(0, math.ceil(remaining))
                    ),
                ),
                RColor.green,
            )
        )

    def _command_set_interval(
        self,
        source: CommandSource,
        context: Dict[str, Any],
    ) -> None:
        minutes_value = context.get("minutes")
        if not isinstance(minutes_value, int) or isinstance(
            minutes_value,
            bool,
        ):
            source.reply(
                self._styled_text(
                    self.config.messages.config_save_failed,
                    RColor.red,
                )
            )
            return

        minimum_minutes = max(
            1,
            (self.config.warning_seconds + 59) // 60,
        )
        if minutes_value < minimum_minutes:
            source.reply(
                self._styled_text(
                    self._format_message(
                        self.config.messages.interval_too_short,
                        minimum_minutes=minimum_minutes,
                    ),
                    RColor.red,
                )
            )
            return

        new_config = self.config.with_interval_minutes(minutes_value)
        try:
            self.server.save_config_simple(
                new_config.to_dict(),
                CONFIG_FILE_NAME,
            )
        except OSError as error:
            self.server.logger.error(
                "Failed to save AutoSaveRestart config: %s",
                error,
            )
            source.reply(
                self._styled_text(
                    self.config.messages.config_save_failed,
                    RColor.red,
                )
            )
            return

        with self._lock:
            if self._shutdown:
                return

            self.config = new_config
            if not self._flow_active:
                self._reset_auto_cycle_locked()

        source.reply(
            self._styled_text(
                self._format_message(
                    self.config.messages.interval_updated,
                    minutes=minutes_value,
                ),
                RColor.green,
            )
        )

    def _command_guard_on(self, source: CommandSource) -> None:
        with self._lock:
            if self._shutdown:
                return
            self._guard_enabled = True
            self._guard_halted = False
            self._startup_failures = 0
            self._crash_times.clear()
        self._apply_exit_flag()
        source.reply(
            self._styled_text(
                self.config.messages.guard_resumed,
                RColor.green,
            )
        )

    def _command_guard_off(self, source: CommandSource) -> None:
        with self._lock:
            if self._shutdown:
                return
            self._guard_enabled = False
        self._apply_exit_flag()
        source.reply(
            self._styled_text(
                self.config.messages.guard_off,
                RColor.yellow,
            )
        )

    def _proxy_clear_safe_locked(self) -> bool:
        return (self.config.proxy_maintenance.enabled and self._startup_done
                and self._pending_stop is None and self.server.is_server_running()
                and self.server.is_server_startup())

    def _clear_proxy_maintenance_locked(self, source: Optional[CommandSource] = None) -> None:
        config = self.config.proxy_maintenance
        try:
            if request_maintenance(config):
                request_maintenance(config, False)
                self.server.logger.info("代理维护已解除：%s", config.server)
                if source is not None:
                    source.reply(self._styled_text("代理维护已解除。", RColor.aqua))
            elif source is not None:
                source.reply(self._styled_text("服务器已就绪，代理未处于维护状态。", RColor.yellow))
        except ProxyMaintenanceError as error:
            message = f"未能确认代理维护已解除：{error}。服务端就绪后可执行 {self.config.command_root} start 重试。"
            self.server.logger.warning(message)
            if source is not None:
                source.reply(self._styled_text(message, RColor.red))

    def _command_maintenance(
        self, source: CommandSource, context: Optional[Dict[str, Any]] = None,
    ) -> None:
        reason = self.config.maintenance_kick_reason
        seconds = None
        if context is not None and "reason" in context:
            try:
                argument = read_maintenance_line(context["reason"], "踢出理由", maximum=1024)
            except ValueError as error:
                source.reply(self._styled_text(str(error), RColor.red))
                return
            words = argument.split(maxsplit=1)
            if words and words[0].lstrip("+-−.,，＋－．")[:1].isdigit():
                try:
                    seconds = parse_duration(words[0])
                except ValueError:
                    seconds = None
                if seconds is None:
                    source.reply(self._styled_text("维护时长无效，请使用 5m、90s 或 1h30m 等格式。", RColor.red))
                    return
                if len(words) > 1:
                    reason = words[1]
            else:
                reason = argument
        if seconds is not None:
            self._start_manual_flow(source, FlowKind.MAINTENANCE, seconds, custom_message=reason)
            return
        self._enter_maintenance(source, reason)

    def _enter_maintenance(
        self, source: CommandSource, reason: str, *, generation: Optional[int] = None,
    ) -> None:
        with self._lock:
            if self._shutdown or (generation is not None and (
                not self._is_action_allowed_locked(generation) or not self.server.is_server_running()
            )):
                return
            if self._maintenance and not self._maintenance_starting:
                source.reply(self._styled_text("已处于维护停服状态。", RColor.yellow))
                return
            if self.config.proxy_maintenance.enabled:
                try:
                    request_maintenance(self.config.proxy_maintenance, True)
                except ProxyMaintenanceError as error:
                    message = f"未能确认代理已进入维护：{error}。本次未踢出玩家或发送停服指令。"
                    self.server.logger.warning(message)
                    source.reply(self._styled_text(message, RColor.red))
                    return
            self._maintenance = True
            self._maintenance_starting = self._maintenance_start_queued = False
            server_running = self.server.is_server_running()
            if server_running or self._pending_stop is not None:
                self._pending_stop = StopIntent.MAINTENANCE
            self._abort_flow_locked()
            self._cancel_guard_restart_locked()
            self._announcement_generation += 1
            self._next_auto_save_at = None
            self._next_restart_at = None
            self._awaiting_startup = True

        self._apply_exit_flag()
        if server_running:
            if reason:
                self.server.execute(f"essentials:kickall {reason}")
            if not self.server.stop() and self.server.is_server_running():
                with self._lock:
                    self._pending_stop = None
                    self._maintenance = False
                if self.server.is_server_startup():
                    self.handle_server_startup(clear_proxy=False)
                message = "Minecraft 未接受停服请求。请检查服务端状态。"
                if self.config.proxy_maintenance.enabled:
                    message += f"服务端就绪后可执行 {self.config.command_root} start 解除代理维护。"
                self.server.logger.warning(message)
                source.reply(self._styled_text(message, RColor.red))
                return
        source.reply(self._styled_text(
            "已进入维护停服。Minecraft 停止后，请在 MCDR 控制台执行 "
            f"{self.config.command_root} start 立即启动。",
            RColor.gold,
        ))

    def _command_start(self, source: CommandSource) -> None:
        with self._lock:
            if self._shutdown:
                return
            if self._pending_stop is StopIntent.MAINTENANCE:
                self._maintenance_start_queued = True
                source.reply(self._styled_text("已登记启动，待本次维护停服确认后立即启动。", RColor.aqua))
                return
            if self._proxy_clear_safe_locked() and not self._maintenance:
                self._clear_proxy_maintenance_locked(source)
                return
            if self._pending_stop is not None or self.server.is_server_running() or self._maintenance_starting:
                source.reply(self._styled_text(self.config.messages.server_already_running, RColor.yellow))
                return
            self._cancel_guard_restart_locked()
            self._maintenance_starting = self._maintenance
        self._start_now(source)

    def _start_now(self, source: Optional[CommandSource]) -> None:
        with self._lock:
            if self._shutdown or (source is None and not self._maintenance_starting):
                return
        started = self.server.start()
        if started:
            self._apply_exit_flag()
        else:
            with self._lock:
                self._maintenance_starting = False
        message = self.config.messages.start_requested if started else self.config.messages.start_failed
        if source is not None:
            source.reply(self._styled_text(message, RColor.aqua if started else RColor.red))
        elif started:
            self.server.logger.info("Minecraft start requested after maintenance stop")
        else:
            self.server.logger.error("Minecraft failed to start; maintenance hold retained")

    def _command_shutdown(
        self,
        source: CommandSource,
        context: Optional[Dict[str, Any]] = None,
    ) -> None:
        delay_seconds = self._resolve_delay_seconds(source, context)
        if delay_seconds is None:
            return
        if delay_seconds > 0:
            # 预约关服：等待期间保持守护开启，到点由流程关闭守护并停服，
            # 这样中途取消仍可正常继续运行。
            self._start_manual_flow(
                source,
                FlowKind.SHUTDOWN,
                delay_seconds,
            )
            return

        with self._lock:
            if self._shutdown:
                return
            self._guard_enabled = False
            self._maintenance = self._maintenance_starting = self._maintenance_start_queued = False
            self._pending_stop = StopIntent.SHUTDOWN
            self._abort_flow_locked()
            self._cancel_guard_restart_locked()
            self._announcement_generation += 1
        self._apply_exit_flag()

        if self.server.is_server_running():
            self.server.stop_exit()
        else:
            self.server.exit()

        source.reply(
            self._styled_text(
                self.config.messages.shutdown_done,
                RColor.gold,
                bold=True,
            )
        )

    # ------------------------------------------------------------------
    # 循环公告
    # ------------------------------------------------------------------

    def _command_announce_status(self, source: CommandSource) -> None:
        announcement = self.config.announcement
        if announcement.enabled:
            interval = self._format_duration(announcement.interval_seconds)
            text = f"循环公告每 {interval} 发送一次：{announcement.text}"
        else:
            text = "循环公告未启用。"
        source.reply(self._styled_text(text, RColor.aqua))

    def _command_announce_set(self, source: CommandSource, context: Dict[str, Any]) -> None:
        parts = context["announcement"].split(maxsplit=1)
        seconds = parse_duration(parts[0]) if parts else None
        text = normalize_announcement_text(parts[1]) if len(parts) == 2 else ""
        if seconds is None or not text:
            source.reply(self._styled_text(
                f"请执行 {self.config.command_root} announce set <时长> <文字>，例如 1m 欢迎加入服务器。",
                RColor.red,
            ))
            return
        self._update_announcement(source, AnnouncementConfig(seconds, text))

    def _command_announce_off(self, source: CommandSource) -> None:
        self._update_announcement(source, AnnouncementConfig())

    def _update_announcement(self, source: CommandSource, announcement: AnnouncementConfig) -> None:
        new_config = replace(self.config, announcement=announcement)
        try:
            self.server.save_config_simple(new_config.to_dict(), CONFIG_FILE_NAME)
        except (OSError, UnicodeError) as error:
            self.server.logger.error("Failed to save AutoSaveRestart config: %s", error)
            source.reply(self._styled_text(self.config.messages.config_save_failed, RColor.red))
            return

        with self._lock:
            if self._shutdown:
                return
            self.config = new_config
            self._refresh_announcement_locked()
        self._command_announce_status(source)

    def _refresh_announcement_locked(self) -> None:
        self._announcement_generation += 1
        announcement = self.config.announcement
        if not announcement.enabled or self._maintenance or not self._startup_done:
            return
        deadline = time.monotonic() + announcement.interval_seconds
        future = self.server.schedule_task(
            self._announcement_worker(self._announcement_generation, announcement, deadline)
        )
        future.add_done_callback(self._on_cycle_done)

    async def _announcement_worker(
        self, generation: int, announcement: AnnouncementConfig, deadline: float,
    ) -> None:
        def active() -> bool:
            with self._lock:
                return not self._shutdown and generation == self._announcement_generation

        def send() -> bool:
            if not active() or not self.server.is_server_running():
                return False
            try:
                self._deliver(Broadcast(announcement.text))
            except (OSError, UnicodeError) as error:
                self.server.logger.error("Failed to send periodic announcement: %s", error)
            return True

        while await self._wait_until(deadline, active):
            if not await self._run_on_executor(send):
                return
            deadline += announcement.interval_seconds
            now = time.monotonic()
            if deadline <= now:
                deadline = now + announcement.interval_seconds

    # ------------------------------------------------------------------
    # 排期
    # ------------------------------------------------------------------

    def _reset_auto_cycle_locked(self) -> None:
        # 递增 generation 后原周期协程会在下一个检查点退出，无需取消其 future。
        self._generation += 1
        self._cycle_future = None
        self._next_auto_save_at = time.monotonic() + self.config.interval_seconds
        self._schedule_auto_cycle_locked(increment_generation=False)

    def _schedule_auto_cycle_locked(
        self,
        *,
        increment_generation: bool = True,
    ) -> None:
        """
        按「保存时间」与「重启时间」中较早的一个安排下一次流程。

        两个时间都以 monotonic 绝对时刻保存，因此 delay 指令只需修改
        _next_restart_at 即可生效，不必重新累计整个间隔。
        """
        if self._shutdown or self._awaiting_startup or self._maintenance or self._pending_stop is not None:
            return

        if increment_generation:
            self._generation += 1
        generation = self._generation
        now = time.monotonic()

        if self._next_auto_save_at is None:
            self._next_auto_save_at = now + self.config.interval_seconds

        restart_at = self._next_restart_at
        if (
            restart_at is not None
            and restart_at - self.config.warning_seconds <= self._next_auto_save_at
        ):
            target = restart_at
            kind = FlowKind.RESTART
        else:
            target = self._next_auto_save_at
            kind = FlowKind.SAVE

        prewarning_delay = target - now - self.config.warning_seconds
        if prewarning_delay < 0:
            prewarning_delay = 0

        self._phase = Phase.WAITING
        self._flow_active = False
        self._flow_kind = kind
        self._countdown_remaining = 0
        self._cancel_reason = None
        self._cancel_requested = False
        self._current_flow_save_at = None

        future = self.server.schedule_task(
            self._automatic_cycle(generation, prewarning_delay, kind, restart_at=target if kind is FlowKind.RESTART else None)
        )
        self._cycle_future = future
        future.add_done_callback(self._on_cycle_done)

    async def _automatic_cycle(
        self,
        generation: int,
        prewarning_delay: float,
        kind: FlowKind,
        *,
        restart_at: Optional[float] = None,
    ) -> None:
        if restart_at is not None:
            prewarning_delay = restart_at - self.config.warning_seconds - time.monotonic()
        if not await self._interruptible_sleep(prewarning_delay, generation):
            await self._announce_cancellation_if_needed(generation)
            self._finish_flow(generation, kind, scheduled_restart_at=restart_at)
            return

        with self._lock:
            ready = self._is_action_allowed_locked(generation)
            if ready:
                deadline = restart_at if restart_at is not None else time.monotonic() + self.config.warning_seconds
                self._flow_active = True
                self._flow_kind = kind
                self._phase = Phase.WARNING
                self._next_auto_save_at = None
                self._current_flow_save_at = deadline

        if ready:
            await self._run_save_flow(generation, kind, deadline=deadline, scheduled_restart_at=restart_at)
        else:
            await self._announce_cancellation_if_needed(generation)
            self._finish_flow(generation, kind, scheduled_restart_at=restart_at)

    async def _delayed_manual_cycle(
        self,
        generation: int,
        kind: FlowKind,
        delay_seconds: int,
        deadline: float,
        actor: str,
        custom_message: Optional[str],
        source: CommandSource,
    ) -> None:
        uses_full_countdown = kind in (FlowKind.RESTART, FlowKind.MAINTENANCE)
        warning_seconds = min(
            APPOINTMENT_COUNTDOWN_SECONDS if uses_full_countdown else self.config.warning_seconds,
            delay_seconds,
        )
        delegated = False
        try:
            if delay_seconds > warning_seconds or not uses_full_countdown:
                if not await self._run_delayed_phase(
                    generation, kind, delay_seconds, deadline, warning_seconds, actor,
                    None if kind is FlowKind.MAINTENANCE else custom_message,
                ):
                    return

            delegated = True
            await self._run_save_flow(
                generation, kind, warning_seconds=warning_seconds, deadline=deadline,
                custom_message=custom_message, maintenance_source=source if kind is FlowKind.MAINTENANCE else None,
            )
        except asyncio.CancelledError:
            pass
        finally:
            if not delegated:
                # 取消可能是「协程被整体取消」也可能是「检查点提前 return」，
                # 两条路径都要在这里播报，否则玩家看不到流程已被取消。
                try:
                    await self._announce_cancellation_if_needed(generation)
                finally:
                    self._finish_flow(generation, kind)

    async def _run_delayed_phase(
        self,
        generation: int,
        kind: FlowKind,
        delay_seconds: int,
        deadline: float,
        warning_seconds: int,
        actor: str,
        custom_message: Optional[str],
    ) -> bool:
        """
        推进预约等待阶段，返回 False 表示流程被取消或插件正在卸载。

        等待期间维持自动保存节奏：长时预约（如 2 小时）不会因为流程占用
        而停止保存，避免崩溃时丢失这段时间的进度。
        """
        config_snapshot = self.config
        action = self._flow_action_text(kind)
        started_at = deadline - delay_seconds
        flow_start_at = deadline - warning_seconds
        announce_points = self._announce_points(
            delay_seconds,
            max(MIN_ANNOUNCE_REMAINING_SECONDS, warning_seconds),
            deadline,
        )
        next_save_at = started_at + config_snapshot.interval_seconds

        if not await self._broadcast_async(
            Broadcast(
                self._restart_template(custom_message, delay_seconds) if custom_message is not None else
                self._format_message(
                    config_snapshot.messages.schedule_announce,
                    action=action,
                    actor=actor,
                    remaining=self._format_duration(delay_seconds),
                ),
                RColor.gold,
                bold=True,
            ),
            generation,
        ):
            return False

        while True:
            with self._lock:
                if self._shutdown or self._cancel_requested:
                    return False
                if not self._is_generation_valid_locked(generation):
                    return False

            now = time.monotonic()
            candidates = []
            if announce_points:
                candidates.append(announce_points[0][0])
            if next_save_at < flow_start_at:
                candidates.append(next_save_at)
            if not candidates:
                break

            wake_at = min(candidates)
            if wake_at > now:
                if not await self._interruptible_sleep(wake_at - now, generation):
                    return False
                now = time.monotonic()

            if now >= flow_start_at:
                break
            if announce_points and now >= announce_points[0][0] - 0.5:
                _due_at, remaining_seconds = announce_points.pop(0)
                if not await self._broadcast_async(
                    Broadcast(
                        self._restart_template(custom_message, remaining_seconds) if custom_message is not None else
                        self._format_message(
                            config_snapshot.messages.schedule_tick,
                            action=action,
                            remaining=self._format_duration(
                                remaining_seconds
                            ),
                        ),
                        RColor.yellow,
                    ),
                    generation,
                ):
                    return False
                continue

            if now >= next_save_at:
                next_save_at = now + config_snapshot.interval_seconds
                if not await self._execute_periodic_save(
                    config_snapshot,
                    generation,
                ):
                    return False

        return await self._interruptible_sleep(flow_start_at - time.monotonic(), generation)

    @staticmethod
    def _announce_points(
        delay_seconds: int,
        floor_seconds: int,
        deadline: float,
    ) -> "list[Tuple[float, int]]":
        """
        计算折半播报的触发时刻与对应的剩余秒数。

        以剩余时间连续减半生成：30 分钟依次为 15 分、7 分 30 秒、3 分 45 秒……
        剩余时间降到下限后停止，由正式流程接管。
        """
        points = []
        remaining = float(delay_seconds)
        while True:
            next_remaining = remaining / 2.0
            if next_remaining <= floor_seconds:
                break
            remaining = next_remaining
            points.append((deadline - remaining, int(remaining)))
        return points

    async def _execute_periodic_save(
        self,
        config_snapshot: AutoSaveConfig,
        generation: int,
    ) -> bool:
        """预约等待期间的自动保存：只播报提示并保存，不进入倒计时流程。"""
        if not await self._broadcast_async(
            Broadcast(config_snapshot.messages.saving, RColor.aqua),
            generation,
        ):
            return False
        return await self._execute_save_async(
            config_snapshot.save_command,
            generation,
        )

    def _flow_templates(
        self,
        config_snapshot: AutoSaveConfig,
        kind: FlowKind,
    ) -> Tuple[str, str, str, str]:
        messages = config_snapshot.messages
        if kind is FlowKind.SHUTDOWN:
            return (
                messages.shutdown_warning,
                messages.shutdown_countdown,
                messages.shutting_down,
                messages.shutdown_dispatched,
            )
        if kind is FlowKind.RESTART:
            return (
                messages.restart_warning,
                messages.restart_countdown,
                messages.restarting,
                messages.restart_dispatched,
            )
        return (
            messages.warning,
            messages.countdown,
            messages.saving,
            messages.saved,
        )

    async def _run_save_flow(
        self,
        generation: int,
        kind: FlowKind,
        *,
        warning_seconds: Optional[int] = None,
        deadline: Optional[float] = None,
        scheduled_restart_at: Optional[float] = None,
        custom_message: Optional[str] = None,
        maintenance_source: Optional[CommandSource] = None,
    ) -> None:
        """重启和维护停服使用固定截止时刻。"""
        try:
            if not await self._server_running_async(generation):
                self.server.logger.info(
                    self.config.messages.server_offline
                )
                return

            config_snapshot = self.config
            warning = (
                config_snapshot.warning_seconds
                if warning_seconds is None
                else warning_seconds
            )
            warning_template, countdown_template, busy_template, done_template = (
                self._flow_templates(config_snapshot, kind)
            )

            if kind in (FlowKind.RESTART, FlowKind.MAINTENANCE):
                if deadline is None:
                    deadline = time.monotonic() + warning
                if not await self._run_restart_countdown(
                    generation, deadline, warning, config_snapshot, custom_message,
                    maintenance=kind is FlowKind.MAINTENANCE,
                ):
                    return
            elif not await self._run_save_countdown(
                generation, warning, min(config_snapshot.countdown_seconds, warning),
                warning_template, countdown_template,
            ):
                return

            if not self._set_phase(generation, Phase.SAVING):
                return

            if kind is FlowKind.MAINTENANCE:
                busy_template = "【维护停服】正在保存地图，请稍候……"
            if (custom_message is None or kind is FlowKind.MAINTENANCE) and not await self._broadcast_async(
                Broadcast(busy_template, RColor.aqua, bold=True), generation,
            ):
                return

            if not await self._execute_save_async(
                config_snapshot.save_command,
                generation,
            ):
                return

            if kind is FlowKind.MAINTENANCE and maintenance_source is not None:
                await self._run_on_executor(lambda: self._enter_maintenance(
                    maintenance_source, custom_message or "", generation=generation,
                ))
                return

            if kind is not FlowKind.SAVE:
                await self._dispatch_restart_async(generation)
                return

            await self._broadcast_async(
                Broadcast(
                    done_template,
                    RColor.green,
                    bold=True,
                ),
                generation,
            )
        except asyncio.CancelledError:
            pass
        finally:
            # 取消可能是「协程被整体取消」也可能是「检查点提前 return」，
            # 两条路径都要在这里播报，否则玩家看不到流程已被取消。
            try:
                await self._announce_cancellation_if_needed(generation)
            finally:
                self._finish_flow(generation, kind, scheduled_restart_at=scheduled_restart_at)

    async def _run_save_countdown(
        self, generation: int, warning: int, countdown: int,
        warning_template: str, countdown_template: str,
    ) -> bool:
        if warning > 0:
            self._set_phase(generation, Phase.WARNING)
            message = self._format_message(warning_template, seconds=warning)
            if not await self._broadcast_async(Broadcast(message, RColor.gold), generation):
                return False

        silent_wait = warning - countdown
        if silent_wait > 0:
            self._set_phase(generation, Phase.SILENT_WAIT)
            if not await self._interruptible_sleep(silent_wait, generation):
                return False

        for seconds in range(countdown, 0, -1):
            if not self._set_countdown(generation, seconds):
                return False
            message = self._format_message(countdown_template, seconds=seconds)
            color = RColor.red if seconds <= 5 else RColor.yellow
            if not await self._broadcast_async(Broadcast(message, color, bold=seconds <= 5), generation):
                return False
            if not await self._interruptible_sleep(1, generation):
                return False
        return True

    def _restart_template(self, template: str, seconds: int) -> str:
        return self._format_message(template, seconds=seconds, remaining=self._format_duration(seconds))

    async def _run_restart_countdown(
        self, generation: int, deadline: float, warning: int,
        config: AutoSaveConfig, custom_message: Optional[str], *, maintenance: bool = False,
    ) -> bool:
        limit = warning
        first: Optional[int] = None
        while limit > 0:
            seconds = await self._run_on_executor(
                lambda: self._restart_tick_sync(
                    generation, deadline, limit, first, config, custom_message, maintenance=maintenance,
                ),
            )
            if seconds is None:
                return False
            if seconds == 0:
                break
            if first is None:
                first = seconds

            # 从固定停服时刻反推下一个计时点，避免调度开销逐秒累积。
            if not await self._interruptible_sleep(deadline - seconds + 1 - time.monotonic(), generation):
                return False
            limit = seconds - 1
        return True

    def _restart_tick_sync(
        self, generation: int, deadline: float, limit: int, first: Optional[int],
        config: AutoSaveConfig, custom_message: Optional[str], *, maintenance: bool = False,
    ) -> Optional[int]:
        # 执行器排队期间可能跨过整秒。在发送时取当前值，不补发过期数字。
        seconds = min(limit, math.ceil(deadline - time.monotonic()))
        if seconds <= 0:
            return 0
        first_tick = first is None
        template = custom_message or (
            config.messages.restart_warning if first_tick else config.messages.restart_countdown
        )
        if maintenance:
            template = "【维护停服】服务器将在 {seconds} 秒后停止。"
        color = RColor.red if seconds <= 5 else RColor.gold if first_tick else RColor.yellow
        message = Broadcast(self._restart_template(template, seconds), color, bold=seconds <= 5)
        if not self._set_countdown(generation, seconds) or not self._broadcast_sync(message, generation):
            return None
        marker = first_tick or seconds == (first + 1) // 2
        if not maintenance and config.restart_title and (marker or seconds <= RESTART_TITLE_FINAL_SECONDS):
            self._send_restart_title(generation, seconds, custom_message)
        return seconds

    def _send_restart_title(self, generation: int, seconds: int, custom_message: Optional[str]) -> None:
        # Crucible 1.7.10 的原生命令处理器无法处理空服上的 @a，按玩家名发送。
        with self._lock:
            if not self._is_action_allowed_locked(generation) or not self._online_players:
                return
            players = tuple(self._online_players.items())
            if self._restart_title_generation != generation:
                self._restart_title_generation = generation
                self._restart_title_players.clear()

        final_seconds = seconds <= RESTART_TITLE_FINAL_SECONDS
        color = "red" if final_seconds else "gold"
        subtitle = self._restart_template(custom_message, seconds) if custom_message else "计划重启，请稍后重连"
        title_data = json.dumps({"text": f"{seconds} 秒后重启", "color": color, "bold": True}, ensure_ascii=False)
        subtitle_data = json.dumps({"text": self._sanitize_text(subtitle), "color": "yellow"}, ensure_ascii=False)
        # 最后十秒每秒更新，24 tick 的显示时间覆盖相邻更新之间的少量延迟。
        timing = "0 24 0" if final_seconds else "5 50 10"
        for key, player in players:
            try:
                self.server.execute(f"title {player} times {timing}")
                self.server.execute(f"title {player} subtitle {subtitle_data}")
                self.server.execute(f"title {player} title {title_data}")
                with self._lock:
                    self._restart_title_players.add(key)
            except (OSError, UnicodeError) as error:
                self.server.logger.warning("Failed to send restart title to %s: %s", player, error)

    def _clear_cancelled_title(self, generation: int) -> None:
        with self._lock:
            if not (
                self._is_generation_valid_locked(generation) and self._cancel_requested
                and self._restart_title_generation == generation
            ):
                return
            players = tuple(player for key, player in self._online_players.items() if key in self._restart_title_players)
            self._restart_title_generation = None
            self._restart_title_players.clear()
        if self.server.is_server_running():
            for player in players:
                try:
                    self.server.execute(f"title {player} clear")
                except (OSError, UnicodeError) as error:
                    self.server.logger.warning("Failed to clear restart title for %s: %s", player, error)

    async def _dispatch_restart_async(self, generation: int) -> bool:
        return await self._run_on_executor(
            lambda: self._dispatch_restart_sync(generation)
        )

    def _dispatch_restart_sync(self, generation: int) -> bool:
        with self._lock:
            if not self._is_action_allowed_locked(generation):
                return False
            kind = self._flow_kind
        if not self.server.is_server_running():
            return False

        with self._lock:
            self._pending_stop = StopIntent.SHUTDOWN if kind is FlowKind.SHUTDOWN else StopIntent.RESTART
        if kind is FlowKind.SHUTDOWN:
            # 关服前先关闭守护，否则服务端退出会被 on_server_stop 重新拉起。
            with self._lock:
                self._guard_enabled = False
            self._apply_exit_flag()
            self.server.stop_exit()
            return True

        command = self._sanitize_text(self.config.restart.stop_command)
        self._apply_exit_flag()
        try:
            self.server.execute(command)
        except (OSError, UnicodeError) as error:
            with self._lock:
                self._pending_stop = None
            self._apply_exit_flag()
            self.server.logger.error("Failed to send restart stop command: %s", error)
            return False
        return True

    async def _announce_cancellation_if_needed(
        self,
        generation: int,
    ) -> None:
        with self._lock:
            if self._shutdown or generation != self._generation:
                return
            reason = self._cancel_reason
            kind = self._flow_kind
            clear_title = self._cancel_requested and self._restart_title_generation == generation

        if clear_title:
            await self._run_on_executor(lambda: self._clear_cancelled_title(generation))
        if reason is None:
            return

        message = Broadcast(
            self._format_message(
                self._cancelled_template(kind),
                reason=reason,
            ),
            RColor.red,
            bold=True,
        )
        try:
            await self._broadcast_cancellation_async(message, generation)
        except asyncio.CancelledError:
            return

    def _abort_flow_locked(self) -> None:
        """服务端退出时作废当前流程与排期，不播报取消提示。"""
        self._generation += 1
        self._cycle_future = None
        self._flow_active = False
        self._countdown_remaining = 0
        self._current_flow_save_at = None
        self._cancel_reason = None
        self._cancel_requested = False

    def _finish_flow(
        self, generation: int, kind: FlowKind, *, scheduled_restart_at: Optional[float] = None,
    ) -> None:
        with self._lock:
            if not self._is_generation_valid_locked(generation):
                return

            self._flow_active = False
            self._countdown_remaining = 0
            self._current_flow_save_at = None
            self._cancel_reason = None
            self._cancel_requested = False

            if self._pending_stop is not None:
                # 服务端即将退出，排期推迟到重新启动完成后由 handle_server_startup 建立。
                self._awaiting_startup = True
                self._next_auto_save_at = None
                self._next_restart_at = None
                return

            now = time.monotonic()
            if scheduled_restart_at is not None and self._next_restart_at == scheduled_restart_at:
                self._next_restart_at = self._compute_next_restart_at(now, skip_through=scheduled_restart_at)
            elif self._next_restart_at is not None and self._next_restart_at <= now:
                # 手动流程占用排期时，跳过已过期的重启，避免直接停服而未播报。
                self._next_restart_at = self._compute_next_restart_at(now)
            self._next_auto_save_at = now + self.config.interval_seconds
            self._schedule_auto_cycle_locked()

    def _set_phase(self, generation: int, phase: Phase) -> bool:
        with self._lock:
            if not self._is_action_allowed_locked(generation):
                return False
            self._phase = phase
            if phase is not Phase.COUNTDOWN:
                self._countdown_remaining = 0
            return True

    def _set_countdown(self, generation: int, seconds: int) -> bool:
        with self._lock:
            if not self._is_action_allowed_locked(generation):
                return False
            self._phase = Phase.COUNTDOWN
            self._countdown_remaining = seconds
            return True

    def _is_generation_valid_locked(self, generation: int) -> bool:
        return not self._shutdown and generation == self._generation

    def _is_action_allowed_locked(self, generation: int) -> bool:
        return (
            self._is_generation_valid_locked(generation)
            and not self._cancel_requested
        )

    async def _interruptible_sleep(
        self,
        seconds: float,
        generation: int,
    ) -> bool:
        """
        分段睡眠，逐段检查取消请求与插件卸载状态。

        返回 False 表示流程应提前结束：插件正在卸载，或本轮已被 cancel / interrupt。
        取消检查必须放在这里，否则流程在「预警后的静默等待」阶段收不到取消指令，
        会出现 cancel 之后仍然照常重启的问题。
        """
        def active() -> bool:
            with self._lock:
                return self._is_action_allowed_locked(generation)

        return await self._wait_until(time.monotonic() + seconds, active)

    async def _server_running_async(self, generation: int) -> bool:
        return await self._run_on_executor(
            lambda: self._server_running_sync(generation)
        )

    def _server_running_sync(self, generation: int) -> bool:
        with self._lock:
            if not self._is_action_allowed_locked(generation):
                return False
        return self.server.is_server_running()

    async def _broadcast_async(
        self,
        message: Broadcast,
        generation: int,
    ) -> bool:
        return await self._run_on_executor(
            lambda: self._broadcast_sync(message, generation)
        )

    async def _broadcast_cancellation_async(
        self,
        message: Broadcast,
        generation: int,
    ) -> bool:
        return await self._run_on_executor(
            lambda: self._broadcast_sync(
                message,
                generation,
                allow_cancelled=True,
            )
        )

    def _broadcast_sync(
        self,
        message: Broadcast,
        generation: int,
        *,
        allow_cancelled: bool = False,
    ) -> bool:
        with self._lock:
            if allow_cancelled:
                allowed = self._is_generation_valid_locked(generation)
            else:
                allowed = self._is_action_allowed_locked(generation)
        if not allowed:
            return False
        if not self.server.is_server_running():
            return False

        try:
            self._deliver(message)
        except (OSError, UnicodeError) as error:
            self.server.logger.error(
                "Failed to broadcast AutoSaveRestart message: %s",
                error,
            )
            return False
        return True

    def _deliver(self, message: Broadcast) -> None:
        """
        按 broadcast_mode 发送一条 Broadcast。

        默认 say 模式执行原生 ``say`` 指令并使用 ``§`` 颜色码，兼容 1.7.10 / Thermos，
        不依赖 tellraw 的 JSON，也不受 GTNH 聊天格式化模组影响。
        tellraw 模式保留 RText 富文本，适用于较新版本的服务端。
        """
        body = self._sanitize_text(message.text)
        if not body:
            return

        if self.config.use_tellraw:
            self.server.say(
                RText(
                    body,
                    color=message.color,
                    styles=RStyle.bold if message.bold else None,
                )
            )
            return

        prefix = self._color_code(message.color)
        if message.bold:
            prefix += "\u00a7l"
        self.server.execute("say {}{}\u00a7r".format(prefix, body))

    @staticmethod
    def _color_code(color: Any) -> str:
        """
        获取颜色对应的 § 码。

        MCDR 的 RColor 自带 ``mc_code``（如 ``§6``），优先使用；取不到时按 name 查表
        （单元测试的桩对象属于此情况）。长度不为 2 的码（如 hex 长码）在 1.7.10 上
        无法渲染，返回空串。
        """
        mc_code = getattr(color, "mc_code", None)
        if isinstance(mc_code, str) and len(mc_code) == 2:
            return mc_code

        code = LEGACY_COLOR_CODES.get(
            str(getattr(color, "name", "")),
            "",
        )
        return "\u00a7" + code if code else ""

    async def _execute_save_async(
        self,
        command: str,
        generation: int,
    ) -> bool:
        return await self._run_on_executor(
            lambda: self._execute_save_sync(command, generation)
        )

    def _execute_save_sync(self, command: str, generation: int) -> bool:
        with self._lock:
            if not self._is_action_allowed_locked(generation):
                return False
        if not self.server.is_server_running():
            return False

        command = self._sanitize_text(command)
        if not command:
            return False

        try:
            self.server.execute(command)
        except (OSError, UnicodeError) as error:
            self.server.logger.error(
                "Failed to execute AutoSaveRestart command %r: %s",
                command,
                error,
            )
            return False
        return True

    async def _run_on_executor(self, callback: Callable[[], T]) -> T:
        completion: Future[T] = Future()
        with self._lock:
            if self._shutdown:
                raise asyncio.CancelledError
            self._executor_futures.add(completion)

        def invoke() -> None:
            if not completion.set_running_or_notify_cancel():
                return
            try:
                completion.set_result(callback())
            except BaseException as error:
                completion.set_exception(error)

        try:
            # MCDR 会无条件写入其 future。只等待与取消本插件的桥接对象。
            self.server.schedule_task(invoke)
            return await asyncio.wait_for(
                asyncio.wrap_future(completion),
                timeout=EXECUTOR_WAIT_TIMEOUT_SECONDS,
            )
        finally:
            completion.cancel()
            with self._lock:
                self._executor_futures.discard(completion)

    def _on_cycle_done(self, future: Future[Any]) -> None:
        with self._lock:
            if self._cycle_future is future:
                self._cycle_future = None

        if future.cancelled():
            return

        error = future.exception()
        if error is None:
            return

        self.server.logger.error(
            "Unhandled AutoSaveRestart task error",
            exc_info=(type(error), error, error.__traceback__),
        )

    def _phase_text(self, phase: Phase) -> str:
        messages = self.config.messages
        mapping = {
            Phase.WAITING: messages.phase_waiting,
            Phase.SCHEDULED: messages.phase_scheduled,
            Phase.WARNING: messages.phase_warning,
            Phase.SILENT_WAIT: messages.phase_silent_wait,
            Phase.COUNTDOWN: messages.phase_countdown,
            Phase.SAVING: messages.phase_saving,
            Phase.RESTARTING: messages.phase_restarting,
        }
        return mapping[phase]

    def _remaining_text(self, target: Optional[float]) -> str:
        if target is None:
            return "未知"
        seconds = max(0, math.ceil(target - time.monotonic()))
        return self._format_duration(seconds)

    @staticmethod
    def _format_duration(total_seconds: int) -> str:
        hours, remainder = divmod(total_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        parts = []
        if hours:
            parts.append(f"{hours}小时")
        if minutes:
            parts.append(f"{minutes}分钟")
        if seconds or not parts:
            parts.append(f"{seconds}秒")
        return "".join(parts)

    def _format_message(self, template: str, **values: object) -> str:
        try:
            return template.format(**values)
        except (KeyError, IndexError, ValueError, AttributeError) as error:
            self.server.logger.warning(
                "Invalid AutoSaveRestart message template %r: %s",
                template,
                error,
            )
            return template

    @staticmethod
    def _sanitize_text(text: str) -> str:
        """
        控制台按行读取指令，提示文本中的换行会把一条 ``say`` 拆成两条命令，
        因此统一压缩为单行并去除首尾空白。
        """
        return " ".join(
            str(text).replace("\r", " ").replace("\n", " ").split()
        )

    @staticmethod
    def _styled_text(
        text: str,
        color: RColor,
        *,
        bold: bool = False,
    ) -> RText:
        styles = RStyle.bold if bold else None
        return RText(text, color=color, styles=styles)

    @staticmethod
    def _actor_name(source: CommandSource) -> str:
        if source.is_console:
            return "控制台"
        if source.is_player:
            player = getattr(source, "player", None)
            if isinstance(player, str) and player:
                return player
        return "管理员"


def load_config(server: PluginServerInterface) -> AutoSaveConfig:
    defaults = default_config_dict()
    try:
        raw = server.load_config_simple(
            CONFIG_FILE_NAME,
            defaults,
            failure_policy="regen",
        )
    except (OSError, ValueError, TypeError) as error:
        server.logger.error(
            "Failed to load AutoSaveRestart config; using safe defaults: %s",
            error,
        )
        raw = defaults

    if not isinstance(raw, dict):
        server.logger.error(
            "AutoSaveRestart config root must be a JSON object; using defaults"
        )
        raw = defaults

    config, changed = parse_config(raw)
    if changed:
        try:
            server.save_config_simple(
                config.to_dict(),
                CONFIG_FILE_NAME,
            )
        except OSError as error:
            server.logger.error(
                "Failed to persist normalized AutoSaveRestart config: %s",
                error,
            )

    return config
