from __future__ import annotations

import asyncio
import json
import time
import unittest
from concurrent.futures import Future
from datetime import datetime
from unittest import mock

from stub_mcdr import FakeServer, FakeSource, install_mcdr_stub

install_mcdr_stub()

from autosave.config import default_config_dict, parse_config
from autosave.plugin import AutoSaveManager, FlowKind


class LifecycleServer(FakeServer):
    def stop(self) -> bool:
        self.exit_after_stop = False
        if not self.running:
            return False
        self.execute("stop")
        self.running = False
        return True


class RestartFeaturesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = LifecycleServer()
        self.addCleanup(self.server.close)
        self.source = FakeSource()

    def manager(self, **overrides: object) -> AutoSaveManager:
        raw = default_config_dict()
        raw.update({
            "保存间隔分钟": 60,
            "保存预警秒数": 23,
            "保存倒计时秒数": 2,
            "崩溃守护": False,
            "拉起延迟秒数": 0,
            "重启标题": True,
            "提示文字": {
                "重启预警": "重启 {seconds}",
                "重启倒计时": "重启 {seconds}",
                "预约播报": "重启 {remaining}",
            },
        })
        raw.update(overrides)
        manager = AutoSaveManager(self.server, parse_config(raw)[0])
        self.addCleanup(manager.shutdown)
        return manager

    def wait_for(self, predicate, timeout: float = 3.0) -> bool:
        end = time.monotonic() + timeout
        while not predicate() and time.monotonic() < end:
            time.sleep(0.01)
        return bool(predicate())

    def title_seconds(self) -> list[int]:
        prefix = "title Steve title "
        return [
            int(json.loads(cmd[len(prefix):])["text"].split()[0])
            for cmd in self.server.commands if cmd.startswith(prefix)
        ]

    def test_empty_server_countdown_does_not_call_title(self) -> None:
        manager = self.manager()
        with mock.patch("autosave.plugin.time", monotonic=lambda: 100.0):
            manager._restart_tick_sync(0, 105.0, 5, None, manager.config, None)
        self.assertTrue(any(cmd.startswith("say ") for cmd in self.server.commands))
        self.assertFalse(any(cmd.startswith("title ") for cmd in self.server.commands))

    def test_only_valid_online_players_receive_title_and_clear(self) -> None:
        manager = self.manager()
        manager.handle_player_joined("Steve")
        manager.handle_player_joined("Alex_1")
        manager.handle_player_joined("@a")
        with mock.patch("autosave.plugin.time", monotonic=lambda: 100.0):
            manager._restart_tick_sync(0, 105.0, 5, None, manager.config, "计划 {seconds} 秒")
        player_commands = [cmd.split(maxsplit=3)[1:3] for cmd in self.server.commands if cmd.startswith("title ")]
        self.assertCountEqual(player_commands, [
            [player, action] for player in ("Steve", "Alex_1") for action in ("times", "subtitle", "title")
        ])
        manager.handle_player_left("aLeX_1")
        manager.handle_player_joined("NewPlayer")
        manager._cancel_requested = True
        manager._clear_cancelled_title(0)
        self.assertEqual([cmd for cmd in self.server.commands if cmd.endswith(" clear")], ["title Steve clear"])
        manager.handle_server_stop(0)
        self.assertEqual(manager.online_players(), ())

    def test_automatic_restart_counts_through_entire_warning_window(self) -> None:
        manager = self.manager()
        manager.handle_player_joined("Steve")
        clock = 100.0

        async def advance(seconds: float, generation: int) -> bool:
            nonlocal clock
            clock += seconds
            return generation == manager._generation

        with mock.patch("autosave.plugin.time.monotonic", side_effect=lambda: clock), \
             mock.patch.object(manager, "_interruptible_sleep", side_effect=advance):
            future = self.server.schedule_task(manager._automatic_cycle(0, 0, FlowKind.RESTART))
            future.result(timeout=3)

        self.assertEqual(self.title_seconds(), [23, 12, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1])
        chat = [cmd.split("重启 ")[1].removesuffix("§r") for cmd in self.server.commands
                if cmd.startswith("say ") and "重启 " in cmd]
        self.assertEqual(chat, [str(n) for n in range(23, 0, -1)])
        self.assertAlmostEqual(clock, 123.0)
        self.assertEqual(self.server.commands[-2:], ["save-all", "stop"])

    def test_executor_delay_skips_expired_countdown_numbers(self) -> None:
        manager = self.manager()
        clock = 100.0
        calls = 0

        async def execute(callback):
            nonlocal clock, calls
            calls += 1
            if calls == 2:
                clock += 2.2
            return callback()

        async def advance(seconds: float, generation: int) -> bool:
            nonlocal clock
            clock += max(0, seconds)
            return generation == manager._generation

        with mock.patch("autosave.plugin.time", monotonic=lambda: clock), \
             mock.patch.object(manager, "_run_on_executor", side_effect=execute), \
             mock.patch.object(manager, "_interruptible_sleep", side_effect=advance):
            self.assertTrue(asyncio.run(manager._run_restart_countdown(0, 115.0, 15, manager.config, None)))

        chat = [cmd.split("重启 ")[1].removesuffix("§r") for cmd in self.server.commands
                if cmd.startswith("say ") and "重启 " in cmd]
        self.assertEqual(chat, ["15", *map(str, range(12, 0, -1))])
        self.assertAlmostEqual(clock, 115.0)

    def test_short_appointment_counts_each_second_without_duplicate_titles(self) -> None:
        manager = self.manager()
        manager.handle_player_joined("Steve")
        manager._command_restart(self.source, {"duration": "2s"})
        self.assertIn("从现在开始逐秒播报", self.source.replies[-1])
        self.assertNotIn("折半", self.source.replies[-1])
        self.assertTrue(self.wait_for(lambda: "stop" in self.server.commands))
        self.assertEqual(self.title_seconds(), [2, 1])
        self.assertEqual(sum(cmd.startswith("say ") and "重启 " in cmd
                             for cmd in self.server.commands), 2)

    def test_long_appointment_counts_only_the_final_five_minutes(self) -> None:
        manager = self.manager()
        manager.handle_player_joined("Steve")
        clock = 100.0
        messages: list[tuple[float, str]] = []

        async def advance(seconds: float, generation: int) -> bool:
            nonlocal clock
            clock += seconds
            return generation == manager._generation

        def record(command: str) -> None:
            messages.append((clock, command))

        with mock.patch("autosave.plugin.time", monotonic=lambda: clock), \
             mock.patch.object(manager, "_interruptible_sleep", side_effect=advance), \
             mock.patch.object(self.server, "execute", side_effect=record):
            manager._command_restart(self.source, {"duration": "6m --message 镜像将在 {seconds} 秒后重启"})
            self.assertIn("最后 5 分钟逐秒播报", self.source.replies[-1])
            self.assertTrue(self.wait_for(lambda: any(cmd == "stop" for _, cmd in messages)))

        chat = [(at, cmd) for at, cmd in messages if cmd.startswith("say ") and "镜像将在" in cmd]
        expected_seconds = [360, *range(300, 0, -1)]
        self.assertEqual([at for at, _ in chat], [100.0, *range(160, 460)])
        for (_, cmd), seconds in zip(chat, expected_seconds):
            self.assertIn(f"镜像将在 {seconds} 秒后重启", cmd)
        prefix = "title Steve title "
        titles = [int(json.loads(cmd.removeprefix(prefix))["text"].split()[0])
                  for _, cmd in messages if cmd.startswith(prefix)]
        self.assertEqual(titles, [300, 150, *range(10, 0, -1)])
        self.assertEqual(messages[-1], (460, "stop"))

    def test_empty_custom_message_is_rejected(self) -> None:
        manager = self.manager()
        manager._command_restart(self.source, {"duration": "20s --message "})
        self.assertFalse(manager._flow_active)
        self.assertIn("--message", self.source.replies[-1])

    def test_maintenance_stops_only_minecraft_and_explicit_start_restores_guard(self) -> None:
        manager = self.manager(崩溃守护=True)
        manager.handle_server_startup()
        manager._command_maintenance(self.source)
        self.assertFalse(self.server.is_server_running())
        self.assertEqual(self.server.commands, ["stop"])
        self.assertIs(self.server.exit_after_stop, False)
        self.assertEqual(self.server.stop_exit_calls + self.server.exit_calls, 0)
        manager.handle_server_stop(0)
        manager._command_guard_on(self.source)
        manager._command_status(self.source)
        self.assertIn("维护停服", "\n".join(self.source.replies))
        self.assertEqual(self.server.start_calls, 0)

        self.server.start_result = False
        manager._command_start(self.source)
        manager._command_status(self.source)
        self.assertIn("维护停服", self.source.replies[-1])
        self.server.start_result = True
        manager._command_start(self.source)
        self.assertEqual(self.server.start_calls, 2)
        self.assertTrue(self.server.is_server_running())
        manager.handle_server_start()
        manager.handle_server_startup()
        self.server.running = False
        manager.handle_server_stop(1)
        self.assertTrue(self.wait_for(lambda: self.server.start_calls == 3))

    def test_deliberate_restart_starts_even_when_crash_guard_is_disabled(self) -> None:
        manager = self.manager(保存预警秒数=0, 保存倒计时秒数=0)
        manager._command_restart(self.source)
        self.assertTrue(self.wait_for(lambda: "stop" in self.server.commands))
        self.assertIs(self.server.exit_after_stop, False)
        self.server.running = False
        manager.handle_server_stop(0)
        self.assertTrue(self.wait_for(lambda: self.server.start_calls == 1))

    def test_save_during_shutdown_cannot_erase_a_deliberate_restart(self) -> None:
        manager = self.manager(保存预警秒数=0, 保存倒计时秒数=0)
        manager._command_restart(self.source)
        deadline = time.monotonic() + 3
        while manager._cycle_future is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIsNotNone(manager._cycle_future)
        manager._cycle_future.result(timeout=3)
        self.assertEqual(self.server.commands[-2:], ["save-all", "stop"])

        manager._start_manual_flow(self.source, FlowKind.SAVE)
        self.assertIn("停服", self.source.replies[-1])
        self.server.running = False
        manager.handle_server_stop(0)
        self.assertTrue(self.wait_for(lambda: self.server.start_calls == 1))

    def test_start_in_the_stop_event_gap_waits_for_stop_confirmation(self) -> None:
        manager = self.manager(崩溃守护=True)
        manager.handle_server_startup()
        manager._command_maintenance(self.source)
        self.assertFalse(self.server.is_server_running())
        # MCDR 已报告进程停止，但尚未向插件分发 SERVER_STOP。
        manager._command_start(self.source)
        self.assertEqual(self.server.start_calls, 0)

        manager.handle_server_stop(0)
        self.assertTrue(self.wait_for(lambda: self.server.start_calls == 1))
        manager.handle_server_start()
        manager.handle_server_startup()
        manager._command_status(self.source)
        self.assertNotIn("维护停服", self.source.replies[-1])

    def test_expired_automatic_restart_is_rescheduled_after_a_manual_flow(self) -> None:
        manager = self.manager(定时重启间隔分钟=30)
        manager._next_restart_at = 90.0
        with mock.patch("autosave.plugin.time", monotonic=lambda: 100.0), \
             mock.patch.object(manager, "_schedule_auto_cycle_locked"):
            manager._finish_flow(0, FlowKind.RESTART)
        self.assertEqual(manager._next_restart_at, 1900.0)

    def test_executor_timeout_does_not_cancel_mcdr_future_or_run_late_command(self) -> None:
        manager = self.manager()
        owned_future = Future()
        callback = mock.Mock()
        with mock.patch.object(self.server, "schedule_task", return_value=owned_future) as submit, \
             mock.patch("autosave.plugin.EXECUTOR_WAIT_TIMEOUT_SECONDS", 0.01):
            with self.assertRaises(asyncio.TimeoutError):
                asyncio.run(manager._run_on_executor(callback))
        self.assertFalse(owned_future.cancelled())
        owned_future.set_result(submit.call_args.args[0]())
        callback.assert_not_called()

    def test_announcement_repeats_and_can_be_disabled_live(self) -> None:
        manager = self.manager()
        manager.start()
        manager.handle_server_startup()
        manager._command_announce_set(self.source, {"announcement": "1s 镜像公告"})
        self.assertTrue(self.wait_for(lambda: sum("镜像公告" in cmd for cmd in self.server.commands) >= 2))
        manager._command_announce_off(self.source)
        count = len(self.server.commands)
        time.sleep(1.15)
        self.assertEqual(len(self.server.commands), count)
        self.assertEqual(self.server.saved_configs[-1]["循环公告"]["间隔秒数"], 0)

    def test_daily_restart_time_survives_config_round_trip(self) -> None:
        raw = default_config_dict()
        raw.update({"每日重启时刻": "01:00", "定时重启间隔分钟": 0})
        config, _ = parse_config(raw)
        self.assertEqual(config.to_dict()["每日重启时刻"], "01:00")
        self.assertTrue(config.restart.timed_restart_enabled)
        self.assertEqual(config.restart.seconds_until_next(datetime(2026, 11, 30, 0, 59, 30)), 30)
        self.assertEqual(config.restart.seconds_until_next(datetime(2026, 11, 30, 1, 1)), 23 * 3600 + 59 * 60)
