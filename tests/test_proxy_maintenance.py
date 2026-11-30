import json
import socketserver
import threading
import unittest

from stub_mcdr import FakeSource
from test_restart_features import LifecycleServer
from autosave.config import parse_config
from autosave.plugin import AutoSaveManager

TOKEN = 'test_only_token_' * 3


class BridgeHandler(socketserver.StreamRequestHandler):
    def handle(self):
        request = json.loads(self.rfile.readline())
        self.server.requests.append(request)
        self.server.events.append(request['op'])
        if self.server.response is not None:
            self.wfile.write(self.server.response)
            return
        if request['op'] == 'maintenance_set':
            self.server.active = request['active']
        self.wfile.write((json.dumps(dict(ok=True, server=request['server'],
                                         active=self.server.active)) + '\n').encode())


class ProxyMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.bridge = socketserver.TCPServer(('127.0.0.1', 0), BridgeHandler)
        self.bridge.requests = []
        self.bridge.events = []
        self.bridge.active = False
        self.bridge.response = None
        worker = threading.Thread(target=self.bridge.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        self.addCleanup(self.bridge.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(self.bridge.shutdown)
        self.server = LifecycleServer()
        self.addCleanup(self.server.close)
        self.source = FakeSource()
        self.proxy = {'启用': True, '端口': self.bridge.server_address[1],
                      '子服': 'tks', '密钥': TOKEN, '提示文字': '代理维护中'}

    def manager(self, **overrides):
        config, _ = parse_config({'代理维护': self.proxy, '维护踢出理由': '保存后维护', **overrides})
        manager = AutoSaveManager(self.server, config)
        execute = self.server.execute
        def record(command):
            self.bridge.events.append(command)
            execute(command)
        self.server.execute = record
        return manager

    def test_default_disabled(self):
        manager = self.manager(代理维护={}, 维护踢出理由='')
        manager._command_maintenance(self.source)
        self.assertEqual(self.bridge.events, ['stop'])

    def test_kick_independent_of_bridge(self):
        manager = self.manager(代理维护={})
        manager._command_maintenance(self.source)
        self.assertEqual(self.bridge.events, ['essentials:kickall 保存后维护', 'stop'])

    def test_gate_holds_until_done(self):
        manager = self.manager()
        manager._command_maintenance(self.source)
        self.assertEqual(self.bridge.events, ['maintenance_set', 'essentials:kickall 保存后维护', 'stop'])
        self.assertEqual(self.bridge.requests, [dict(op='maintenance_set', server='tks',
                              token=TOKEN, active=True, message='代理维护中')])
        manager.handle_server_stop(0)
        manager._command_start(self.source)
        manager._command_start(self.source)
        self.assertTrue(self.bridge.active)
        self.assertEqual(len(self.bridge.requests), 1)
        manager.handle_server_startup()
        self.assertEqual(self.bridge.requests[-1], dict(op='maintenance_set', server='tks',
                                                        token=TOKEN, active=False))
        self.assertFalse(self.bridge.active)

    def test_unconfirmed_activation_never_kicks_or_stops(self):
        manager = self.manager()
        for response in [b'{"ok":false,"error":"no"}\n', b'{"ok":true,"server":"sjd","active":true}\n',
                         b'{"ok":true,"server":"tks","active":1}\n', b'{"ok":true,"server":"tks","active":false}\n',
                         b'{"ok":true,"server":"tks","active":true}', b'invalid\n']:
            with self.subTest(response=response), self.assertLogs(self.server.logger, 'WARNING'):
                self.bridge.response = response
                manager._command_maintenance(self.source)
                self.assertEqual(self.server.commands, [])
                self.assertTrue(self.server.running)
                self.assertFalse(manager.maintenance_state()[0])

    def test_start_retries_clear_only_when_ready(self):
        manager = self.manager(维护踢出理由='')
        manager._command_maintenance(self.source)
        manager.handle_server_stop(0)
        manager._command_start(self.source)
        self.bridge.response = b'{"ok":false,"error":"no"}\n'
        with self.assertLogs(self.server.logger, 'WARNING'):
            manager.handle_server_startup()
        self.assertTrue(self.bridge.active)
        self.bridge.response = None
        manager._command_start(self.source)
        self.assertFalse(self.bridge.active)
        self.assertEqual(self.server.start_calls, 1)

    def test_one_off_kick_reason(self):
        manager = self.manager(维护踢出理由='')
        manager._command_maintenance(self.source, {'reason': '一次性 理由'})
        self.assertEqual(self.bridge.events, ['maintenance_set', 'essentials:kickall 一次性 理由', 'stop'])
        self.assertEqual(self.bridge.requests[0]['message'], '代理维护中')

    def test_timed_stop_saves_then_activates_proxy_kicks_and_holds(self):
        manager = self.manager(崩溃守护=True, 播报方式='tellraw')
        manager._command_maintenance(self.source, {'reason': '2s 更新 整合包'})
        self.assertTrue(self.server.running)
        self.assertFalse(self.bridge.active)
        future = manager._cycle_future
        self.assertIsNotNone(future)
        future.result(timeout=5)
        self.assertEqual(self.bridge.events, ['save-all', 'maintenance_set',
                         'essentials:kickall 更新 整合包', 'stop'])
        self.assertEqual(self.bridge.requests[0]['message'], '代理维护中')
        self.assertTrue(all(any(f'{second} 秒' in line and '维护停服' in line
                                for line in self.server.messages) for second in (2, 1)))
        manager.handle_server_stop(0)
        self.assertTrue(manager.maintenance_state()[0])
        self.assertEqual(self.server.start_calls, 0)
        self.assertIsNone(manager._restart_deadline)

    def test_timed_stop_cancel_has_no_save_kick_or_proxy_effect(self):
        manager = self.manager(播报方式='tellraw')
        manager._command_maintenance(self.source, {'reason': '5m 更新整合包'})
        future = manager._cycle_future
        self.assertIsNotNone(future)
        manager._command_cancel(self.source)
        future.result(timeout=3)
        self.assertEqual(self.bridge.events, [])
        self.assertTrue(self.server.running)
        self.assertTrue(any('维护停服' in m and '取消' in m for m in self.server.messages))

    def test_timed_stop_proxy_failure_leaves_backend_running(self):
        manager = self.manager(播报方式='tellraw')
        self.bridge.response = b'{"ok":false}\n'
        with self.assertLogs(self.server.logger, 'WARNING'):
            manager._command_maintenance(self.source, {'reason': '1s'})
            future = manager._cycle_future
            self.assertIsNotNone(future)
            future.result(timeout=4)
        self.assertEqual(self.bridge.events, ['save-all', 'maintenance_set'])
        self.assertTrue(self.server.running)
        self.assertFalse(manager.maintenance_state()[0])

    def test_invalid_duration_is_not_an_immediate_kick_reason(self):
        manager = self.manager()
        for text in ('0s 更新', '-5m', '5min 更新', '1.5s 更新', '999999h', '²s', '5m10x'):
            with self.subTest(text=text):
                manager._command_maintenance(self.source, {'reason': text})
                self.assertEqual(self.bridge.events, [])
                self.assertTrue(self.server.running)
                self.assertIn('时长', self.source.replies[-1])

    def test_short_alias_default_and_legacy_default_config(self):
        for raw in ({}, {'指令别名': ['!!as']}):
            config, _ = parse_config(raw)
            self.assertIn('!!auto', config.command_aliases)
        for aliases in ([], ['!!custom']):
            config, _ = parse_config({'指令别名': aliases})
            self.assertEqual(config.command_aliases, tuple(aliases))

    def test_strict_configuration(self):
        for block in [True, {'启用': 'true'}, {**self.proxy, '端口': True},
                      {**self.proxy, '端口': 65536}, {**self.proxy, '子服': ' '},
                      {**self.proxy, '密钥': ''}, {**self.proxy, '密钥': 'short'},
                      {**self.proxy, '密钥': '!' * 32}, {**self.proxy, '提示文字': []},
                      {**self.proxy, '提示文字': '😀' * 129}]:
            with self.subTest(block=block), self.assertRaises(ValueError):
                parse_config({'代理维护': block})
        with self.assertRaises(ValueError):
            parse_config({'维护踢出理由': '关闭\nstop'})
