import io
import json
import queue
import shutil
import signal
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from audio_backup import AudioBackupRecorder
from ingest import OperationCancelled
from v4_bridge import Bridge
from test_v3_bridge import bridge_with, StartApi, StopApi


LISTING = '''[AVFoundation indev @ 0x1] AVFoundation video devices:
[AVFoundation indev @ 0x1] [0] RODECaster Pro II video decoy
[AVFoundation indev @ 0x1] AVFoundation audio devices:
[AVFoundation indev @ 0x1] [0] MacBook Microphone
[AVFoundation indev @ 0x1] [3] RODECaster Pro II
'''


class FakeProcess:
    def __init__(self):
        self.stdin = io.StringIO()
        self.stderr = io.StringIO('Output #0, wav\nOutput #3, wav\n[silencedetect] silence_start: 1.25\n'
                                  '[silencedetect] silence_end: 8.25 | silence_duration: 7\n')
        self.returncode = None
        self.done = threading.Event()
        self.signals = []

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if timeout is not None:
            self.returncode = 0
            self.done.set()
        else:
            self.done.wait(2)
        return self.returncode

    def send_signal(self, value):
        self.signals.append(value)


class AudioBackupTests(unittest.TestCase):
    @patch('audio_backup.subprocess.run')
    def test_audio_section_device_index_and_missing_device(self, run):
        run.return_value = Mock(stderr=LISTING, returncode=1)
        recorder = AudioBackupRecorder()
        self.assertEqual(recorder.detect_device(), 3)
        self.assertTrue(recorder.device_found)
        self.assertEqual(run.call_args.args[0][-2:], ['-i', ''])
        run.return_value.stderr = LISTING.split('AVFoundation audio devices:')[0]
        self.assertIsNone(recorder.detect_device())
        self.assertFalse(recorder.device_found)
        self.assertIn('not found', recorder.last_error)

    @patch('audio_backup.shutil.which', return_value=None)
    @patch('audio_backup.subprocess.run', side_effect=FileNotFoundError('missing ffmpeg'))
    def test_fallback_and_listing_failure(self, run, which):
        recorder = AudioBackupRecorder()
        self.assertEqual(recorder.ffmpeg, '/opt/homebrew/bin/ffmpeg')
        self.assertIsNone(recorder.detect_device())
        self.assertIn('missing ffmpeg', recorder.last_error)

    def test_silence_events_and_default_no_reset(self):
        recorder = AudioBackupRecorder()
        with patch('audio_backup.subprocess.run') as run:
            recorder._parse_stderr('[silencedetect] silence_start: 0.0001')
            self.assertTrue(recorder.silence_alert)
            recorder._parse_stderr('[silencedetect] silence_end: 6.2 | silence_duration: 6.1999')
            self.assertFalse(recorder.silence_alert)
            run.assert_not_called()
        self.assertEqual([e['ffmpeg_seconds'] for e in recorder.silence_events], [0.0001, 6.2])
        self.assertTrue(all(e['timestamp'].endswith('+00:00') for e in recorder.silence_events))

    def test_silence_timestamps_accept_scientific_notation(self):
        recorder = AudioBackupRecorder()
        recorder._parse_stderr('silence_start: -2.08333e-05')
        recorder._parse_stderr('silence_end: 5.25e+01 | silence_duration: 52.5')
        self.assertEqual([e['ffmpeg_seconds'] for e in recorder.silence_events], [-2.08333e-05, 52.5])

    @patch('audio_backup.subprocess.run', return_value=Mock(stderr=LISTING))
    def test_device_reprobe_preserves_capture_error(self, run):
        recorder = AudioBackupRecorder()
        recorder.process = Mock()
        recorder.process_crashed = True
        recorder.last_error = 'device disconnected during capture'
        self.assertEqual(recorder.detect_device(), 3)
        self.assertEqual(recorder.last_error, 'device disconnected during capture')
        run.side_effect = OSError('device enumeration failed')
        self.assertIsNone(recorder.detect_device())
        self.assertEqual(recorder.last_error, 'device disconnected during capture')

    @patch('audio_backup.subprocess.run', return_value=Mock(returncode=0))
    def test_reset_opt_in_cooldown_and_failed_attempt(self, run):
        recorder = AudioBackupRecorder(auto_reset_coreaudio=True)
        with patch('audio_backup.time.monotonic', side_effect=[0, 1, 301]):
            for _ in range(3):
                recorder._parse_stderr('silence_start: 10')
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0], ['sudo', '-n', 'killall', 'coreaudiod'])
        run.side_effect = subprocess.TimeoutExpired('sudo', 5)
        with patch('audio_backup.time.monotonic', side_effect=[602, 603]):
            recorder._parse_stderr('silence_start: 20')
            recorder._parse_stderr('silence_start: 21')
        self.assertEqual(run.call_count, 3)
        self.assertIsNotNone(recorder.last_error)

    @patch('audio_backup.subprocess.run', return_value=Mock(stderr=LISTING))
    def test_start_reads_stderr_and_stop_verifies_wav(self, run):
        process = FakeProcess()
        with tempfile.TemporaryDirectory() as root, patch('audio_backup.subprocess.Popen', return_value=process) as popen:
            recorder = AudioBackupRecorder()
            self.assertTrue(recorder.start(Path(root) / 'take'))
            command = popen.call_args.args[0]
            self.assertEqual(command[command.index('-i') + 1], ':3')
            graph = command[command.index('-filter_complex') + 1]
            self.assertEqual(graph, '[0:a]asplit=4[a0][a1][a2][a3];'
                             '[a0]pan=stereo|c0=c0|c1=c1,silencedetect=noise=-90dB:d=5[main_mix];'
                             '[a1]pan=mono|c0=c2[mic1];[a2]pan=mono|c0=c3[mic2];'
                             '[a3]pan=mono|c0=c4[mic3]')
            stems = recorder.status()['stem_files']
            self.assertEqual(list(stems), ['main_mix', 'mic1', 'mic2', 'mic3'])
            self.assertEqual(recorder.file_path, stems['main_mix']['file_path'])
            self.assertEqual(command.count('-i'), 1)
            popen.assert_called_once()
            for name, stem in stems.items():
                path = Path(stem['file_path'])
                self.assertTrue(path.name.startswith(f'rodecaster_{name}_'))
                self.assertIn(['-map', f'[{name}]', '-vn', '-ar', '48000', '-c:a', 'pcm_s24le', str(path)],
                              [command[i:i + 8] for i in range(len(command))])
                self.assertFalse(stem['ok'])
                path.write_bytes(b'W' * 100)
            result = recorder.stop()
            self.assertTrue(result['ok'], result)
            self.assertEqual(result['bytes'], 100)
            self.assertEqual(result['stem_files'], recorder.status()['stem_files'])
            self.assertTrue(all(stem['ok'] and stem['bytes'] == 100
                                for stem in result['stem_files'].values()))
            self.assertEqual(len(result['silence_events']), 2)
            self.assertFalse(recorder.status()['recording'])
            self.assertEqual(recorder.stop(), result)

    @patch('audio_backup.subprocess.run', return_value=Mock(stderr=LISTING))
    def test_missing_and_empty_stems_fail_the_take(self, run):
        with tempfile.TemporaryDirectory() as root, patch(
            'audio_backup.subprocess.Popen', return_value=FakeProcess()
        ):
            recorder = AudioBackupRecorder()
            self.assertTrue(recorder.start(root))
            stems = recorder.status()['stem_files']
            for name in ('main_mix', 'mic1'):
                Path(stems[name]['file_path']).write_bytes(b'W' * 100)
            Path(stems['mic3']['file_path']).touch()
            result = recorder.stop()
            self.assertFalse(result['ok'])
            self.assertTrue(result['stem_files']['main_mix']['ok'])
            self.assertEqual(result['file_path'], stems['main_mix']['file_path'])
            for name in ('mic2', 'mic3'):
                self.assertIn(name, result['error'])
                self.assertFalse(result['stem_files'][name]['ok'])
                self.assertEqual(result['stem_files'][name]['bytes'], 0)

    @patch('audio_backup.subprocess.run', return_value=Mock(stderr=LISTING))
    def test_single_wav_capture_remains_available(self, run):
        with tempfile.TemporaryDirectory() as root, patch(
            'audio_backup.subprocess.Popen', return_value=FakeProcess()
        ) as popen:
            recorder = AudioBackupRecorder(split_stems=False)
            self.assertTrue(recorder.start(root))
            command = popen.call_args.args[0]
            self.assertNotIn('-filter_complex', command)
            self.assertIn('silencedetect=noise=-90dB:d=5', command)
            self.assertTrue(Path(recorder.file_path).name.startswith('rodecaster_backup_'))
            Path(recorder.file_path).write_bytes(b'W' * 100)
            result = recorder.stop()
            self.assertTrue(result['ok'], result)
            self.assertEqual(result['stem_files'], {})

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg tools required')
    def test_real_ffmpeg_splits_20_channel_wav(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            source = root / 'multitrack.wav'
            recorder = AudioBackupRecorder()
            subprocess.run([recorder.ffmpeg, '-v', 'error', '-f', 'lavfi', '-i',
                            'sine=frequency=440:sample_rate=48000:duration=2',
                            '-af', 'pan=20C|c0=c0|c1=c0|c2=c0|c3=c0|c4=c0',
                            '-c:a', 'pcm_s24le', str(source)], check=True, timeout=20)
            recorder._stem_paths = {name: str(root / f'{name}.wav') for name in recorder.stem_map}
            subprocess.run([recorder.ffmpeg, '-v', 'error', '-i', str(source),
                            *recorder._output_args()], check=True, timeout=20)
            for name, path in recorder._stem_paths.items():
                with self.subTest(stem=name):
                    probe = subprocess.run([shutil.which('ffprobe'), '-v', 'error', '-select_streams', 'a:0',
                                            '-show_entries', 'stream=channels,sample_rate,codec_name,duration',
                                            '-of', 'json', path], check=True, capture_output=True, timeout=10)
                    stream, = json.loads(probe.stdout)['streams']
                    self.assertEqual(stream['channels'], 2 if name == 'main_mix' else 1)
                    self.assertEqual(stream['sample_rate'], '48000')
                    self.assertEqual(stream['codec_name'], 'pcm_s24le')
                    self.assertAlmostEqual(float(stream['duration']), 2)

    def test_unexpected_exit_retains_stderr_and_is_not_success(self):
        recorder = AudioBackupRecorder()
        recorder.process = Mock(stderr=io.StringIO('device disconnected\n'), returncode=1)
        recorder.process.wait.return_value = 1
        recorder.process.poll.return_value = 1
        recorder._read_stderr()
        self.assertTrue(recorder.process_crashed)
        self.assertIn('device disconnected', recorder.last_error)
        with tempfile.TemporaryDirectory() as root:
            recorder.file_path = str(Path(root) / 'backup.wav')
            Path(recorder.file_path).write_bytes(b'W' * 100)
            self.assertFalse(recorder.stop()['ok'])

    def test_empty_wav_fails(self):
        with tempfile.TemporaryDirectory() as root:
            recorder = AudioBackupRecorder()
            recorder.file_path = str(Path(root) / 'empty.wav')
            Path(recorder.file_path).write_bytes(b'W' * 44)
            self.assertFalse(recorder.stop()['ok'])

    def test_stop_escalates_to_sigint_terminate_and_kill(self):
        recorder = AudioBackupRecorder()
        recorder.process = Mock(returncode=-9)
        recorder.process.poll.return_value = None
        recorder.process.wait.side_effect = [subprocess.TimeoutExpired('ffmpeg', 5)] * 3 + [-9]
        recorder.process.stdin.write.side_effect = BrokenPipeError()
        result = recorder.stop()
        recorder.process.send_signal.assert_any_call(signal.SIGINT)
        recorder.process.terminate.assert_called_once()
        recorder.process.kill.assert_called_once()
        self.assertFalse(result['ok'])

    @patch('audio_backup.subprocess.run', return_value=Mock(stderr=LISTING))
    @patch('audio_backup.subprocess.Popen', side_effect=OSError('cannot capture'))
    def test_spawn_failure_is_reported(self, popen, run):
        with tempfile.TemporaryDirectory() as root:
            recorder = AudioBackupRecorder()
            self.assertFalse(recorder.start(root))
            self.assertIn('cannot capture', recorder.last_error)


class BridgeAudioBackupTests(unittest.TestCase):
    def attach(self, bridge, root):
        bridge.source_root = Path(root)
        bridge.audio_backup_enabled = True
        bridge.audio_backup_error = None
        bridge.audio_backup_result = None
        bridge.audio_backup = Mock(file_path='backup.wav', last_error='USB unavailable')
        bridge.audio_backup.start.return_value = True
        bridge.audio_backup.stop.return_value = {'ok': True, 'file_path': 'backup.wav',
                                                  'bytes': 100, 'silence_events': [], 'error': None}
        return bridge.audio_backup

    def test_just_in_start_failure_of_backup_never_blocks_recording(self):
        api = StartApi(starts_despite_error=True)
        bridge = bridge_with(api)
        with tempfile.TemporaryDirectory() as root:
            recorder = self.attach(bridge, root)
            recorder.start.return_value = False
            result = bridge.start_recording()
            self.assertTrue(result['ok'])
            self.assertTrue(bridge.recording)
            self.assertIn('USB unavailable', bridge.audio_backup_error)
            directory = recorder.start.call_args.args[0]
            self.assertEqual(directory.parent, Path(root) / 'TAKES')

    def test_failed_restart_cannot_reuse_previous_take_success(self):
        bridge = bridge_with(StartApi(True))
        with tempfile.TemporaryDirectory() as root:
            self.attach(bridge, root)
            recorder = AudioBackupRecorder()
            previous = {'ok': True, 'file_path': str(Path(root) / 'previous.wav'),
                        'bytes': 100, 'silence_events': [], 'error': None}
            recorder._stop_result = previous
            recorder.file_path = previous['file_path']
            recorder.thread = Mock()
            recorder.thread.is_alive.return_value = True
            bridge.audio_backup = recorder
            bridge.audio_backup_result = previous
            self.assertTrue(bridge.start_recording()['ok'])
            result = bridge._stop_audio_backup()
            self.assertFalse(result['ok'])
            self.assertIsNone(result['file_path'])
            self.assertEqual(result['bytes'], 0)
            self.assertIn('monitor is still stopping', result['error'])

    def test_stop_and_failed_stop_both_finalize_audio(self):
        for fails in (False, True):
            with self.subTest(fails=fails), tempfile.TemporaryDirectory() as root:
                api = StopApi(stuck_channels={'Channel2'} if fails else set())
                bridge = bridge_with(api)
                recorder = self.attach(bridge, root)
                bridge.recording = True
                bridge.session_started_at = 100
                recorder.stop.side_effect = lambda: (
                    self.assertEqual(len(api.stop_calls), 3) or
                    {'ok': True, 'file_path': 'backup.wav', 'bytes': 100,
                     'silence_events': [], 'error': None}
                )
                with patch('v4_bridge.time.sleep'):
                    if fails:
                        with self.assertRaises(RuntimeError):
                            bridge.stop_recording()
                        self.assertEqual(bridge.last_result['audio_backup']['bytes'], 100)
                    else:
                        self.assertEqual(bridge.stop_recording()['audio_backup']['bytes'], 100)
                        bridge.stop_recording()
                recorder.stop.assert_called_once()

    @patch('v4_bridge.obs_recording_status', return_value=False)
    @patch('v4_bridge.obs_request')
    def test_obs_start_stop_and_audio_failure_are_independent(self, request, status):
        bridge = bridge_with(StartApi(True))
        bridge.recorder_mode = 'obs'
        bridge.obs_host, bridge.obs_port, bridge.obs_timeout, bridge.obs_password = 'localhost', 4455, 1, None
        with tempfile.TemporaryDirectory() as root:
            recorder = self.attach(bridge, root)
            recorder.start.side_effect = OSError('audio failed')
            with patch('v4_bridge.obs_recording_status', return_value=True):
                self.assertTrue(bridge.start_recording()['ok'])
            self.assertTrue(bridge.stop_recording()['ok'])
            recorder.stop.assert_called_once()

    def test_prepare_reports_presence_without_gating_obs(self):
        bridge = Bridge.__new__(Bridge)
        bridge.recorder_mode = 'obs'
        bridge.status = lambda: {'obs': {'reachable': True}}
        bridge.audio_backup = Mock()
        for device, expected in [(None, False), (3, True)]:
            bridge.audio_backup.detect_device.return_value = device
            self.assertEqual(bridge.prepare()['rodecaster_usb_detected'], expected)

    def test_queue_and_failed_worker_preserve_audio_receipt(self):
        bridge = Bridge.__new__(Bridge)
        bridge.audio_backup_result = {
            'ok': True, 'file_path': 'main_mix.wav', 'bytes': 100,
            'stem_files': {'main_mix': {'ok': True, 'file_path': 'main_mix.wav', 'bytes': 100}},
        }
        bridge.post_cancel_event = threading.Event()
        bridge.post_queue = queue.Queue()
        with tempfile.TemporaryDirectory() as root:
            bridge.source_root = Path(root)
            bridge.extensions = {'.mov'}
            queued = bridge._queue_post_record(100, 200)
            self.assertEqual(queued['audio_backup'], bridge.audio_backup_result)
            job = bridge.post_queue.get_nowait()
            bridge.post_status = queued
            bridge._post_progress('creating_proxies', job['id'])({'completedFiles': 1})
            self.assertEqual(bridge.post_status['audio_backup'], bridge.audio_backup_result)
            from test_v3_bridge import OneJobQueue
            bridge.post_queue = OneJobQueue(job)
            bridge._process_post_job = Mock(side_effect=RuntimeError('proxy failed'))
            bridge._persist_runtime_state = Mock()
            with patch('v4_bridge.notify_studio'):
                with self.assertRaises(StopIteration):
                    bridge._post_worker()
            self.assertEqual(bridge.post_status['audio_backup'], bridge.audio_backup_result)
            self.assertEqual(bridge._persist_runtime_state.call_args.args[1]['audio_backup'], bridge.audio_backup_result)

    def test_fast_worker_terminal_receipt_is_not_overwritten_by_queue(self):
        bridge = Bridge.__new__(Bridge)
        bridge.audio_backup_result = {'ok': True, 'file_path': 'backup.wav', 'bytes': 100}
        bridge.post_cancel_event = threading.Event()
        states = []
        bridge._persist_runtime_state = lambda key, value: states.append(value['state'])
        bridge.post_queue = Mock()
        # Simulate a worker finishing as soon as the job becomes available.
        bridge.post_queue.put.side_effect = lambda job: states.append('complete')
        with tempfile.TemporaryDirectory() as root:
            bridge.source_root = Path(root)
            bridge.extensions = {'.mov'}
            bridge._queue_post_record(100, 200)
        self.assertEqual(states, ['running', 'complete'])

    def test_cancelled_worker_preserves_audio_receipt(self):
        from test_v3_bridge import OneJobQueue
        bridge = Bridge.__new__(Bridge)
        receipt = {'ok': True, 'file_path': 'backup.wav', 'bytes': 100}
        bridge.post_queue = OneJobQueue({'id': 'cancelled', 'audio_backup': receipt})
        bridge._process_post_job = Mock(side_effect=OperationCancelled('cancelled'))
        bridge._persist_runtime_state = Mock()
        with patch('v4_bridge.notify_studio'):
            with self.assertRaises(StopIteration):
                bridge._post_worker()
        self.assertEqual(bridge.last_result['audio_backup'], receipt)
        self.assertEqual(bridge._persist_runtime_state.call_args.args[1]['audio_backup'], receipt)

    def test_retry_preserves_receipt_without_restarting_audio(self):
        import time
        from test_v3_bridge import BridgePostRecordRetryTests
        fixture = BridgePostRecordRetryTests()
        receipt = {'ok': True, 'file_path': 'backup.wav', 'bytes': 100}
        now = time.time()
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            for channel in ('Channel1', 'Channel2', 'Channel3'):
                (root / f'take_{channel}.mov').write_bytes(b'movie')
            state = fixture.failed_state(now - 5, now + 1)
            state['postRecordVerification']['audio_backup'] = receipt
            bridge = fixture.bridge(root, state)
            bridge.audio_backup = Mock()
            result = bridge.retry_failed_post_record()
            self.assertEqual(result['audio_backup'], receipt)
            self.assertEqual(bridge.post_queue.get_nowait()['audio_backup'], receipt)
            self.assertEqual(state['postRecordVerification']['audio_backup'], receipt)
            bridge.audio_backup.start.assert_not_called()

    def test_status_has_required_audio_fields(self):
        bridge = Bridge.__new__(Bridge)
        bridge.audio_backup_enabled = True
        bridge.audio_backup = AudioBackupRecorder()
        status = bridge._audio_backup_status()
        self.assertTrue(status['enabled'])
        self.assertFalse(status['recording'])
        self.assertTrue({'enabled', 'recording', 'device_found', 'file_path', 'silence_alert',
                         'silence_events_count', 'last_error', 'stem_files'} <= status.keys())


if __name__ == '__main__':
    unittest.main()
