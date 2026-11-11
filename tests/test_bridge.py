"""Regression checks use temporary configuration and fake serial; no device writes."""
import json
import hashlib
from pathlib import Path
import sys
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from bridge.app import Bridge, Canvas, create_runtime, handler_for, load_config
from bridge.serial_link import SerialLink
from bridge.sources import LogObserver, quota_error_message
from bridge.live_renderer import LiveRenderer


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        config = load_config()
        config.update(source='demo', serial_port='')
        # These configuration tests exercise manually selected cities.
        config['weather']['auto_location'] = False
        self.bridge = Bridge(config, Path(self.tmp.name) / 'config.json')

    def pending_update(self):
        self.bridge._set_program_update('restarting', 100, 'waiting',
            confirm_after=time.time()-1, confirm_deadline=time.monotonic()+45,
            previous_boot_id=42)

    @unittest.skipUnless(shutil.which('node'), 'Node.js for browser state checks')
    def test_update_browser_status_and_lightweight_polling(self):
        subprocess.run([shutil.which('node'), str(Path(__file__).with_name('test_update_ui.js'))],
                       check=True, capture_output=True, text=True)

    @unittest.skipUnless(shutil.which('node'), 'Node.js for browser state checks')
    def test_launch_at_login_browser_state(self):
        subprocess.run([shutil.which('node'), str(Path(__file__).with_name('test_login_ui.js'))],
                       check=True, capture_output=True, text=True)

    @unittest.skipUnless(shutil.which('node'), 'Node.js for browser state checks')
    def test_quit_browser_state(self):
        subprocess.run([shutil.which('node'), str(Path(__file__).with_name('test_quit_ui.js'))],
                       check=True, capture_output=True, text=True)

    def test_quit_api_validates_requests_and_only_dispatches_once(self):
        dispatched = threading.Event()
        callback = self.bridge.on_quit = Mock(side_effect=dispatched.set)
        self.bridge.config['show_menu_bar_icon'] = False
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler_for(self.bridge))
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            url = 'http://127.0.0.1:%d/api/quit' % server.server_port
            for body, content_type, status in ((b'{}', 'text/plain', 415),
                    (b'[]', 'application/json', 400), (b'null', 'application/json', 400),
                    (b'{"extra":true}', 'application/json', 400),
                    (b'broken', 'application/json', 400),
                    (b' '*129, 'application/json', 400)):
                with self.subTest(body=body), self.assertRaises(HTTPError) as caught:
                    urlopen(Request(url, data=body, headers={'Content-Type': content_type}))
                self.assertEqual(caught.exception.code, status)
                caught.exception.close()
            with self.assertRaises(HTTPError) as caught:
                urlopen(url)
            self.assertEqual(caught.exception.code, 404)
            caught.exception.close()
            with self.bridge.program_update_lock:
                with self.assertRaises(HTTPError) as caught:
                    urlopen(Request(url, data=b'{}', headers={'Content-Type': 'application/json'}))
                self.assertEqual(caught.exception.code, 409)
                caught.exception.close()
            callback.assert_not_called()
            self.assertFalse(self.bridge.quit_requested.is_set())
            for _ in range(2):
                with urlopen(Request(url, data=b'{}', headers={'Content-Type': 'application/json'})) as response:
                    self.assertEqual(json.load(response), {'ok': True})
            self.assertTrue(dispatched.wait(timeout=1))
            callback.assert_called_once_with()
            self.assertTrue(self.bridge.quit_requested.is_set())
            with patch.object(self.bridge, '_update_device_program') as upload, \
                 self.assertRaisesRegex(RuntimeError, '正在退出'):
                self.bridge.update_device_program(source_bytes=b'print(1)')
            upload.assert_not_called()
            self.assertFalse(self.bridge.config['show_menu_bar_icon'])
            self.assertFalse(self.bridge.config_path.exists())
        finally:
            server.shutdown(); server.server_close(); worker.join(timeout=2)

    def test_cli_quit_returns_response_and_stops_without_deadlock(self):
        with patch('bridge.app.ThreadingHTTPServer', side_effect=lambda address, handler:
                   ThreadingHTTPServer((address[0], 0), handler)):
            bridge, server, _ = create_runtime(self.bridge.config_path,
                                              overrides={'source': 'demo', 'serial_port': ''})
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            request = Request('http://127.0.0.1:%d/api/quit' % server.server_port,
                              data=b'{}', headers={'Content-Type': 'application/json'})
            with urlopen(request, timeout=3) as response:
                self.assertEqual(json.load(response), {'ok': True})
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
        finally:
            server.shutdown(); server.server_close(); bridge.close()

    def test_launch_at_login_api_shares_state_without_serial_or_config_changes(self):
        enabled = False
        def set_enabled(value):
            nonlocal enabled
            enabled = value
            return enabled
        self.bridge.get_launch_at_login = lambda: enabled
        self.bridge.set_launch_at_login = set_enabled
        self.bridge.config['show_menu_bar_icon'] = False
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler_for(self.bridge))
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            base = 'http://127.0.0.1:%d' % server.server_port
            with patch.object(self.bridge, 'reconfigure') as reconfigure:
                for value in (True, False):
                    request = Request(base+'/api/launch-at-login',
                                      data=json.dumps({'enabled': value}).encode(),
                                      headers={'Content-Type': 'application/json'})
                    with urlopen(request) as response:
                        self.assertEqual(json.load(response), {'ok': True, 'launch_at_login': value})
                    with urlopen(base+'/api/config') as response:
                        self.assertEqual(json.load(response)['launch_at_login'], value)
                    with urlopen(base+'/api/state?preview=0') as response:
                        state = json.load(response)
                    self.assertEqual(state['launch_at_login'], value)
                    self.assertFalse(state['show_menu_bar_icon'])
                reconfigure.assert_not_called()
            for body in ({'enabled': 'false'}, {'enabled': 1}, {'enabled': None},
                         {}, [], {'enabled': True, 'path': '/tmp/other.plist'}):
                with self.subTest(body=body), self.assertRaises(HTTPError) as caught:
                    urlopen(Request(base+'/api/launch-at-login', data=json.dumps(body).encode(),
                                    headers={'Content-Type': 'application/json'}))
                self.assertEqual(caught.exception.code, 400)
                caught.exception.close()
            self.assertFalse(enabled)
            self.bridge.set_launch_at_login = Mock(side_effect=PermissionError('read-only'))
            with self.assertRaises(HTTPError) as caught:
                urlopen(Request(base+'/api/launch-at-login', data=b'{"enabled":true}',
                                headers={'Content-Type': 'application/json'}))
            self.assertEqual(caught.exception.code, 500)
            self.assertIn('read-only', json.load(caught.exception)['error'])
            caught.exception.close()
            self.bridge.set_launch_at_login = None
            self.bridge.get_launch_at_login = None
            self.assertIsNone(self.bridge.config_view()['launch_at_login'])
            with self.assertRaises(HTTPError) as caught:
                urlopen(Request(base+'/api/launch-at-login', data=b'{"enabled":true}',
                                headers={'Content-Type': 'application/json'}))
            self.assertEqual(caught.exception.code, 500)
            self.assertIn('macOS', json.load(caught.exception)['error'])
            caught.exception.close()
            self.assertFalse(self.bridge.config_path.exists())
        finally:
            server.shutdown(); server.server_close(); worker.join(timeout=2)

    def test_update_pauses_sources_preview_and_manual_communication_then_resumes(self):
        self.bridge.config['source'] = 'hybrid'
        self.bridge._set_program_update('uploading', 45, 'uploading')
        with patch.object(self.bridge, '_refresh_quota') as quota, \
             patch.object(self.bridge, '_refresh_weather') as weather, \
             patch.object(self.bridge.reset_feed, 'refresh') as news, \
             patch.object(self.bridge.observer, 'poll') as logs, \
             patch.object(self.bridge, '_render_preview') as render:
            self.bridge.refresh_quota(); self.bridge.refresh_weather(); self.bridge.refresh_reset(force=True)
            self.bridge.tick(send=False)
            self.assertNotIn('frame', self.bridge.read())
            for call in (self.bridge.sync_now, self.bridge.reconnect_serial):
                with self.assertRaisesRegex(RuntimeError, '通讯已暂停'):
                    call()
            for worker in (quota, weather, news, logs, render):
                worker.assert_not_called()
            self.bridge._set_program_update('failed', 45, 'stopped')
            self.assertFalse(self.bridge.update_active.is_set())
            self.assertTrue(all(wake.is_set() for wake in (
                self.bridge.quota_wake, self.bridge.weather_wake, self.bridge.reset_wake)))
            self.bridge.refresh_quota(); self.bridge.refresh_weather(); self.bridge.refresh_reset(force=True)
            for worker in (quota, weather, news):
                worker.assert_called_once()

    def test_upload_waits_for_inflight_work_and_holds_exclusive_channel_until_restart(self):
        entered, release, uploaded = threading.Event(), threading.Event(), threading.Event()
        failures = []
        source = b'from program_update import ProgramUpdater\n'
        def existing_request():
            with self.bridge.quota_refresh_lock:
                entered.set()
                release.wait(timeout=5)
        def upload(data, **kwargs):
            self.assertEqual(data, source)
            self.assertTrue(self.bridge.tick_lock.locked())
            self.assertTrue(self.bridge.weather_refresh_lock.locked())
            self.assertTrue(self.bridge.reset_refresh_lock.locked())
            uploaded.set()
            kwargs['progress'](1, 1)
            return dict(target='/sd/main.py', size=len(data), sha256=hashlib.sha256(data).hexdigest(),
                        backup=True, restart_ms=0)
        def run_update():
            try:
                self.bridge.update_device_program(source_bytes=source, source_name='main.py')
            except Exception as exc:
                failures.append(exc)
        inflight = threading.Thread(target=existing_request)
        updater = threading.Thread(target=run_update)
        with patch.object(self.bridge.link, 'info', return_value={'connected': True}), \
             patch.object(self.bridge.link, 'update_program', side_effect=upload):
            self.bridge.link.device_boot_id = 42
            inflight.start(); self.assertTrue(entered.wait(timeout=1)); updater.start()
            try:
                self.assertTrue(self.bridge.update_active.wait(timeout=1))
                self.assertFalse(uploaded.is_set())
            finally:
                release.set(); inflight.join(timeout=2); updater.join(timeout=2)
        self.assertFalse(updater.is_alive())
        self.assertEqual(failures, [])
        self.assertTrue(uploaded.is_set())
        self.assertTrue(self.bridge.update_active.is_set())
        self.assertEqual(self.bridge.program_update['status'], 'restarting')
        self.assertTrue(self.bridge._confirm_program_update(dict(connected=True, ack_at=time.time()+1, device_boot_id=43)))
        self.assertFalse(self.bridge.update_active.is_set())

    def test_failed_upload_releases_all_communication_locks(self):
        with patch.object(self.bridge.link, 'info', return_value={'connected': True}), \
             patch.object(self.bridge.link, 'update_program', side_effect=OSError('upload failed')):
            with self.assertRaises(OSError):
                self.bridge.update_device_program(source_bytes=b'print(1)\n', source_name='main.py')
        self.assertEqual(self.bridge.program_update['status'], 'failed')
        self.assertFalse(self.bridge.update_active.is_set())
        for lock in (self.bridge.sync_lock, self.bridge.tick_lock, self.bridge.quota_refresh_lock,
                     self.bridge.weather_refresh_lock, self.bridge.reset_refresh_lock):
            self.assertFalse(lock.locked())

    def test_waiting_for_requests_does_not_block_connection_keepalive(self):
        self.bridge._set_program_update('preparing', 0, 'waiting for requests')
        ticked = threading.Event()
        worker = threading.Thread(target=self.bridge.loop)
        with self.bridge.reconfigure_lock, \
             patch.object(self.bridge, 'apply_device_settings', side_effect=AssertionError('settings during update')), \
             patch.object(self.bridge.link, 'poll', return_value=False), \
             patch.object(self.bridge, 'tick', side_effect=lambda: ticked.set()):
            worker.start()
            try:
                self.assertTrue(ticked.wait(timeout=1))
            finally:
                self.bridge.stop.set(); worker.join(timeout=2)
        self.assertFalse(worker.is_alive())

    def test_update_http_only_returns_progress_and_rejects_other_device_actions(self):
        self.bridge._set_program_update('uploading', 37, 'uploading')
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler_for(self.bridge))
        worker = threading.Thread(target=server.serve_forever, daemon=True); worker.start()
        try:
            base = 'http://127.0.0.1:%d' % server.server_port
            with patch('bridge.app.list_ports', side_effect=AssertionError('scan during upload')), \
                 patch.object(self.bridge, '_render_preview', side_effect=AssertionError('render during upload')):
                with urlopen(base+'/api/program-state') as response:
                    data = response.read()
                self.assertEqual(json.loads(data)['program_update']['progress'], 37)
                self.assertLess(len(data), 1024)
                with urlopen(base+'/api/state') as response:
                    self.assertNotIn('frame', json.load(response))
                with urlopen(base+'/api/ports') as response:
                    self.assertEqual(json.load(response), [])
                for path in ('/api/sync', '/api/device-touch', '/api/bluetooth/connect', '/api/quit'):
                    with self.assertRaises(HTTPError) as caught:
                        urlopen(Request(base+path, data=b'{}', headers={'Content-Type':'application/json'}))
                    self.assertEqual(caught.exception.code, 409)
                    caught.exception.close()
        finally:
            server.shutdown(); server.server_close(); worker.join(timeout=2)

    def test_unchanged_city_saves_offline(self):
        with patch('bridge.app.geocode_city', side_effect=OSError('offline')) as geo:
            self.bridge.save_config({'utc_offset_minutes': 60,
                'weather': {'enabled': True, 'city': self.bridge.config['weather']['city']}})
        geo.assert_not_called()
        self.assertEqual(json.loads(self.bridge.config_path.read_text())['utc_offset_minutes'], 60)

    def test_changed_city_failure_keeps_configuration(self):
        before = self.bridge.config_view()
        with patch('bridge.app.geocode_city', side_effect=OSError('offline')):
            with self.assertRaises(OSError):
                self.bridge.save_config({'weather': {'city': '杭州'}})
        self.assertEqual(self.bridge.config_view(), before)
        self.assertFalse(self.bridge.config_path.exists())

    def test_changed_city_geocodes_once(self):
        with patch('bridge.app.geocode_city', return_value={'city': '杭州', 'latitude': 30.27, 'longitude': 120.15}) as geo:
            self.bridge.save_config({'weather': {'city': '杭州'}})
        geo.assert_called_once_with('杭州')
        self.assertEqual(self.bridge.config['weather']['latitude'], 30.27)

    def test_invalid_city_never_calls_network(self):
        with patch('bridge.app.geocode_city') as geo:
            with self.assertRaises(ValueError):
                self.bridge.save_config({'weather': {'city': ''}})
        geo.assert_not_called()

    def test_menu_bar_visibility_persists_without_replacing_serial_link(self):
        link = self.bridge.link
        changed = self.bridge.on_menu_bar_visibility_changed = Mock()
        self.assertTrue(self.bridge.config_view()['show_menu_bar_icon'])
        self.bridge.save_config({'show_menu_bar_icon': False})
        self.assertFalse(load_config(self.bridge.config_path)['show_menu_bar_icon'])
        self.assertFalse(self.bridge.read(include_frame=False)['show_menu_bar_icon'])
        self.assertIs(self.bridge.link, link)
        changed.assert_called_once_with()
        self.bridge.save_config({'utc_offset_minutes': 60})
        self.assertFalse(self.bridge.config_view()['show_menu_bar_icon'])
        changed.assert_called_once_with()
        self.bridge.save_config({'show_menu_bar_icon': True})
        self.assertTrue(load_config(self.bridge.config_path)['show_menu_bar_icon'])
        self.assertTrue(self.bridge.read(include_frame=False)['show_menu_bar_icon'])
        self.assertIs(self.bridge.link, link)
        self.assertEqual(changed.call_count, 2)

    def test_menu_bar_visibility_does_not_wait_for_busy_serial_exchange(self):
        saved = threading.Event()
        errors = []
        def save():
            try:
                self.bridge.save_config({'show_menu_bar_icon': False})
            except Exception as exc:
                errors.append(exc)
            finally:
                saved.set()
        with self.bridge.tick_lock:
            worker = threading.Thread(target=save)
            worker.start()
            completed_while_busy = saved.wait(timeout=1)
        worker.join(timeout=2)
        self.assertTrue(completed_while_busy)
        self.assertEqual(errors, [])
        self.assertFalse(self.bridge.config_view()['show_menu_bar_icon'])

    def test_menu_bar_visibility_rejects_non_boolean_without_saving(self):
        before = self.bridge.config_view()
        changed = self.bridge.on_menu_bar_visibility_changed = Mock()
        for value in ('false', 0, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.bridge.save_config({'show_menu_bar_icon': value})
        self.assertEqual(self.bridge.config_view(), before)
        self.assertFalse(self.bridge.config_path.exists())
        changed.assert_not_called()

    def test_update_requires_changed_boot(self):
        self.pending_update()
        info = {'connected': True, 'ack_at': time.time(), 'device_boot_id': 42}
        self.assertFalse(self.bridge._confirm_program_update(info))
        self.assertEqual(self.bridge.read()['program_update']['status'], 'restarting')
        info['device_boot_id'] = 43
        self.assertTrue(self.bridge._confirm_program_update(info))
        self.assertEqual(self.bridge.read()['program_update']['status'], 'success')

    def test_missing_boot_cannot_confirm(self):
        self.pending_update()
        self.assertFalse(self.bridge._confirm_program_update({'connected': True, 'ack_at': time.time()}))

    def test_update_timeout_and_retry(self):
        self.pending_update()
        self.bridge.program_update['confirm_deadline'] = time.monotonic()-1
        self.bridge._confirm_program_update({'connected': False})
        self.assertEqual(self.bridge.read()['program_update']['status'], 'failed')
        with patch.object(self.bridge, '_update_device_program', return_value={'ok': True}):
            self.assertEqual(self.bridge.update_device_program(), {'ok': True})

    def test_duplicate_update_keeps_pending_result(self):
        self.pending_update()
        with self.assertRaises(RuntimeError):
            self.bridge.update_device_program()
        self.assertEqual(self.bridge.read()['program_update']['status'], 'restarting')

    def test_frame_version_omits_unchanged_frame_and_isolates_state(self):
        first = self.bridge.read()
        cached = self.bridge.read(frame_version=first['frame_version'])
        self.assertNotIn('frame', cached)
        cached['packet']['q5'] = -1
        self.assertNotEqual(self.bridge.read()['packet']['q5'], -1)
        self.assertLess(len(json.dumps(cached)), len(json.dumps(first))/20)
        self.assertNotIn('frame', self.bridge.read(include_frame=False))

    def test_background_communication_renders_only_when_preview_requested(self):
        with patch('bridge.app.time.time', return_value=1790056800), \
             patch('bridge.app.Canvas', wraps=Canvas) as canvas:
            bridge = Bridge(self.bridge.config, self.bridge.config_path)
            with patch.object(bridge.link, 'exchange', side_effect=lambda p, *args: p) as exchange:
                for _ in range(3):
                    bridge.tick(poll=False)
                    self.assertNotIn('frame', bridge.read(include_frame=False))
                self.assertEqual(exchange.call_count, 3)
                bridge.sync_now()
                bridge.reconnect_serial()
                canvas.assert_not_called()
                first = bridge.read()
                self.assertTrue(first['frame'])
                self.assertEqual(canvas.call_count, 1)
                bridge.tick(poll=False)
                self.assertNotIn('frame', bridge.read(frame_version=first['frame_version']))
                self.assertEqual(canvas.call_count, 1)
                bridge.link.set_device_ui(page='settings')
                bridge.tick(poll=False)
                self.assertIn('frame', bridge.read(frame_version=first['frame_version']))
                self.assertEqual(canvas.call_count, 2)
                bridge.tick(poll=False)
                bridge.read(include_frame=False)
                self.assertEqual(canvas.call_count, 2)

    def test_frame_invalidates_on_page_change(self):
        before = self.bridge.read()['frame_version']
        self.bridge.link.set_device_ui(page='settings')
        self.bridge.tick(send=False, poll=False)
        self.assertIn('frame', self.bridge.read(frame_version=before))

    def test_idle_preview_is_released_and_rebuilt_without_stopping_device_updates(self):
        with patch('bridge.app.time.monotonic', return_value=100) as clock, \
             patch('bridge.app.time.time', return_value=1790056800), \
             patch('bridge.app.Canvas', wraps=Canvas) as canvas:
            first = self.bridge.read()
            frame = self.bridge.preview_frame
            clock.return_value = 130
            self.bridge.read(frame_version=first['frame_version'])
            clock.return_value = 180
            self.bridge.tick(send=False, poll=False)
            self.bridge.read(include_frame=False)
            self.assertIs(self.bridge.preview_frame, frame)
            clock.return_value = 190
            self.bridge.tick(send=False, poll=False)
            self.assertEqual(self.bridge.preview_frame, [])
            self.assertIsNone(self.bridge.preview_key)
            self.assertIsNone(self.bridge.preview_version)
            self.assertEqual(self.bridge.read(include_frame=False)['packet']['page'],
                             first['packet']['page'])
            self.assertTrue(self.bridge.read()['frame'])
            self.assertEqual(canvas.call_count, 2)

    def test_background_workers_are_bounded_and_cannot_start_after_close(self):
        release = threading.Event()
        self.bridge.background(lambda: release.wait(timeout=5))
        active = self.bridge.threads[0]
        try:
            for _ in range(20):
                self.bridge.background(lambda: None)
                worker = self.bridge.threads[-1]
                worker.join(timeout=1)
                self.assertFalse(worker.is_alive())
                self.assertIn(active, self.bridge.threads)
                self.assertLessEqual(len(self.bridge.threads), 2)
        finally:
            release.set()
            self.bridge.close()
        self.assertFalse(active.is_alive())
        work = Mock()
        self.bridge.background(work)
        work.assert_not_called()

    def test_settings_preview_indicator_uses_serial_connection(self):
        self.bridge.link.set_device_ui(page='settings')
        for connected,color in ((False,(239,68,68)),(True,(22,215,141)),(False,(239,68,68))):
            info = dict(self.bridge.link.info(),connected=connected)
            with patch.object(self.bridge.link,'info',return_value=info):
                self.bridge.tick(send=False,poll=False)
            dot = next(op for op in self.bridge.read()['frame'] if op[:4]==['circle',313,7,2])
            self.assertEqual(dot[4],color)

    def test_http_frame_protocol_and_legacy_client(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler_for(self.bridge))
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            url = 'http://127.0.0.1:%d/api/state' % server.server_port
            with patch.object(self.bridge, '_render_preview', side_effect=AssertionError('hidden preview')):
                with urlopen(url+'?preview=0') as r: hidden = json.load(r)
                self.assertNotIn('frame', hidden)
            with urlopen(url) as r: full = json.load(r)
            with urlopen(url+'?frame_version='+full['frame_version']) as r: small = json.load(r)
            self.assertIn('frame', full)
            self.assertNotIn('frame', small)
        finally:
            server.shutdown()
            server.server_close()
            worker.join()

    def test_sync_partial_failure_reported(self):
        self.bridge.config['source'] = 'hybrid'
        with patch.object(self.bridge, 'refresh_quota', return_value='额度模拟失败'), \
             patch.object(self.bridge, 'refresh_weather', return_value=None), \
             patch.object(self.bridge, 'refresh_reset', return_value=None), \
             patch.object(self.bridge.observer, 'poll'):
            state = self.bridge.sync_now()
        self.assertFalse(state['sync']['ok'])
        self.assertEqual(state['sync']['results']['quota']['status'], 'failed')
        self.assertEqual(state['sync']['results']['weather']['status'], 'ok')
        self.assertEqual(state['sync']['results']['clock']['status'], 'skipped')

    def test_sync_demo_is_skipped(self):
        state = self.bridge.sync_now()
        self.assertTrue(state['sync']['ok'])
        self.assertTrue(all(r['status']=='skipped' for r in state['sync']['results'].values()))

    def test_bluetooth_reconnect_same_port_releases_old_stream_first(self):
        port = '/dev/cu.SerialModule'
        self.bridge.config.update(serial_port=port, baudrate=9600)
        old = SerialLink(port, 9600)
        self.bridge.link = old
        old.conn = FakeSerial()

        def connect(address):
            self.assertEqual(address, 'aa:bb:cc:dd:ee:ff')
            self.assertIsNone(old.conn)
            self.assertEqual(self.bridge.config['serial_port'], '')
            return port

        with patch('bridge.bluetooth_devices.serial_port_for_device', side_effect=connect), \
             patch.object(self.bridge, 'reconnect_serial',
                          return_value={'serial': {'error': None}}) as handshake:
            self.assertEqual(self.bridge.connect_bluetooth('aa:bb:cc:dd:ee:ff'), port)
        self.assertIsNot(self.bridge.link, old)
        self.assertEqual(self.bridge.config['baudrate'], 9600)
        handshake.assert_called_once_with()

    def test_invalid_bluetooth_address_does_not_close_current_stream(self):
        old = self.bridge.link
        with self.assertRaises(ValueError):
            self.bridge.connect_bluetooth('invalid')
        self.assertIs(self.bridge.link, old)


class FakeSerial:
    def __init__(self, messages=()):
        self.messages = list(messages)
        self.writes = []
    def read(self, _):
        return (json.dumps(self.messages.pop(0)).encode()+b'\n') if self.messages else b''
    def write(self, data):
        self.writes.append(json.loads(data))
        return len(data)
    def close(self):
        pass


class SerialTests(unittest.TestCase):
    def test_clock_retries_until_acknowledged(self):
        link = SerialLink('fake', 115200)
        link.conn = FakeSerial()
        link.last_time_sync = time.monotonic()
        link.request_time_sync()
        with patch('bridge.serial_link.time.monotonic', return_value=100):
            link.exchange({'seq': 1})
        with patch('bridge.serial_link.time.monotonic', return_value=105):
            link.exchange({'seq': 2})
            self.assertEqual(len(link.conn.writes), 2)
            self.assertTrue(all(p['time_sync'] for p in link.conn.writes))
            link._accept_standard_response({'v': 1, 'type': 'ack', 'seq': 2})
        with patch('bridge.serial_link.time.monotonic', return_value=110):
            link.exchange({'seq': 3})
        self.assertFalse(link.conn.writes[-1]['time_sync'])
        self.assertIsNotNone(link.last_time_sync_at)

    def test_chunk_error_without_next_is_not_hidden(self):
        link = SerialLink('fake', 115200)
        link.conn = FakeSerial([{'v': 1, 'type': 'update_ack', 'stage': 'chunk',
                                 'ok': False, 'error': 'no space'}])
        with self.assertRaisesRegex(RuntimeError, 'no space'):
            link._wait_update_ack('chunk', expected_next=2, timeout=.05)

    def test_end_error_is_not_hidden(self):
        link = SerialLink('fake', 115200)
        link.conn = FakeSerial([{'v': 1, 'type': 'update_ack', 'stage': 'end',
                                 'ok': False, 'error': 'checksum mismatch'}])
        with self.assertRaisesRegex(RuntimeError, 'checksum mismatch'):
            link._wait_update_ack('complete', timeout=.05)

    def test_reconnect_resets_ack_sequence(self):
        link = SerialLink('fake', 115200)
        link.last_ack_seq = 20
        link.close()
        link.sent[1] = (time.monotonic(), False)
        link._accept_standard_response({'v': 1, 'type': 'ack', 'seq': 1})
        self.assertEqual(link.last_ack_seq, 1)
        self.assertTrue(link.info()['connected'])


class SourceTests(unittest.TestCase):
    def test_running_task_wins_over_recent_completion(self):
        observer = LogObserver('/unused')
        now = time.time()
        observer.activity = {'running': {'at': now-5, 'status': 'RUNNING', 'model': 'a'},
                             'done': {'at': now, 'status': 'DONE', 'model': 'b'}}
        state = observer.current_activity(300)
        self.assertEqual((state['status'], state['running_count'], state['model']), ('RUNNING', 1, 'a'))
        observer.activity['running']['at'] = now-301
        self.assertEqual(observer.current_activity(300)['status'], 'DONE')

    def test_error_message_does_not_expose_raw_details(self):
        self.assertNotIn('SECRET', quota_error_message(RuntimeError('SECRET')))
        self.assertIn('超时', quota_error_message(TimeoutError()))

    def test_renderer_retains_last_valid_version(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/'renderer.py'
            path.write_text('class EmbeddedDisplay: pass')
            renderer = LiveRenderer(path)
            valid = renderer.display_type()
            with patch.object(Path, 'read_bytes', side_effect=AssertionError('cache miss')):
                self.assertIs(renderer.display_type(), valid)
            path.write_text('syntax error !')
            self.assertIs(renderer.display_type(), valid)
            self.assertIsNotNone(renderer.error)
            path.write_text('class EmbeddedDisplay: pass\n')
            self.assertIsNotNone(renderer.display_type())
            self.assertIsNone(renderer.error)


if __name__ == '__main__':
    unittest.main()
