import os
import io
import json
import queue
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from audio_backup import AudioBackupRecorder, resolve_coreaudio_helper, wav_duration_seconds
from ingest import OperationCancelled
from v4_bridge import Bridge
from test_v3_bridge import bridge_with, StartApi, StopApi


LISTING = '''[AVFoundation indev @ 0x1] AVFoundation video devices:
[AVFoundation indev @ 0x1] [0] RODECaster Pro II video decoy
[AVFoundation indev @ 0x1] AVFoundation audio devices:
[AVFoundation indev @ 0x1] [0] MacBook Microphone
[AVFoundation indev @ 0x1] [3] RODECaster Pro II
'''

COREAUDIO_DEVICES = json.dumps([
    {"id": 10, "uid": "BuiltInMic", "name": "Mac Mini Microphone", "channels": 1, "sample_rate": 48000},
    {"id": 21, "uid": "RodeStereoUID", "name": "RODECaster Pro II Main Stereo", "channels": 2, "sample_rate": 48000},
    {"id": 22, "uid": "RodeMultiUID", "name": "RODECaster Pro II Main Multitrack", "channels": 20, "sample_rate": 48000},
])


def write_test_wav(path, duration_sec=2.0, channels=2, sample_rate=48000, bits=24):
    """Write a minimal valid RIFF WAV header claiming duration_sec of PCM audio."""
    block_align = channels * (bits // 8)
    byte_rate = sample_rate * block_align
    data_size = int(round(duration_sec * sample_rate)) * block_align
    # Keep test files tiny on disk while storing an accurate RIFF data chunk size
    # (for small durations write actual payload; for large simulated takes write header + sample bytes).
    payload = b"\x00" * min(data_size, 1024)
    fmt_chunk = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, channels, sample_rate, byte_rate, block_align, bits)
    data_header = struct.pack("<4sI", b"data", data_size)
    riff_size = 4 + len(fmt_chunk) + 8 + data_size
    header = struct.pack("<4sI4s", b"RIFF", min(riff_size, 0xFFFFFFFF), b"WAVE")
    Path(path).write_bytes(header + fmt_chunk + data_header + payload)


class FakeCaptureProcess:
    def __init__(self, dropped_frames=0, sample_rate=48000, channels=20, exit_code=0,
                 ready_line=None, extra_stderr=b""):
        self.stdout = io.BytesIO()
        ready = ready_line if ready_line is not None else (
            f'READY {{"id":22,"uid":"RodeMultiUID","name":"RODECaster Pro II Main Multitrack",'
            f'"channels":{channels},"sample_rate":{sample_rate},"buffer_seconds":16.0}}\n'
        ).encode()
        stats = (
            f'STATS {{"frames_written":96000,"dropped_frames":{dropped_frames},"callbacks":188,'
            f'"sample_rate":{sample_rate},"channels":{channels},"duration_sec":2.0,'
            f'"device_died":false,"format_changed":false,"stalled":false}}\n'
        ).encode()
        self.stderr = io.BytesIO(ready + extra_stderr + stats)
        self.returncode = None
        self._exit_code = exit_code
        self.done = threading.Event()
        self.signals = []

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if timeout is not None:
            self.returncode = self._exit_code
            self.done.set()
        else:
            self.done.wait(2)
        return self.returncode

    def send_signal(self, value):
        self.signals.append(value)

    def terminate(self):
        self.signals.append(signal.SIGTERM)

    def kill(self):
        self.signals.append(signal.SIGKILL)


class FakeProcess:
    def __init__(self, exit_code=0):
        self.stdin = io.StringIO()
        self.stderr = io.StringIO('Output #0, wav\nOutput #3, wav\n[silencedetect] silence_start: 1.25\n'
                                  '[silencedetect] silence_end: 8.25 | silence_duration: 7\n')
        self.returncode = None
        self._exit_code = exit_code
        self.done = threading.Event()
        self.signals = []

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if timeout is not None:
            self.returncode = self._exit_code
            self.done.set()
        else:
            self.done.wait(2)
        return self.returncode

    def send_signal(self, value):
        self.signals.append(value)


class AudioBackupTests(unittest.TestCase):
    @patch('audio_backup.subprocess.run')
    def test_coreaudio_device_detection_prefers_multitrack_and_handles_missing(self, run):
        run.return_value = Mock(stdout=COREAUDIO_DEVICES, stderr='', returncode=0)
        recorder = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
        device = recorder.detect_device()
        self.assertEqual(device['uid'], 'RodeMultiUID')
        self.assertEqual(device['channels'], 20)
        self.assertEqual(device['sample_rate'], 48000)
        self.assertTrue(recorder.device_found)
        self.assertEqual(run.call_args.args[0], ['/fake/coreaudio_capture', '--list-devices'])

        # Exact match wins over higher-channel substring match.
        stereo_recorder = AudioBackupRecorder(
            device_match='RODECaster Pro II Main Stereo',
            capture_helper='/fake/coreaudio_capture',
        )
        self.assertEqual(stereo_recorder.detect_device()['uid'], 'RodeStereoUID')

        # Missing device reports error cleanly.
        run.return_value = Mock(stdout='[]', stderr='', returncode=0)
        self.assertIsNone(recorder.detect_device())
        self.assertFalse(recorder.device_found)
        self.assertIn('not found', recorder.last_error)

    @patch('audio_backup.subprocess.run')
    def test_audio_section_device_index_and_missing_device_avfoundation(self, run):
        run.return_value = Mock(stderr=LISTING, returncode=1)
        recorder = AudioBackupRecorder(backend='avfoundation')
        self.assertEqual(recorder.detect_device(), 3)
        self.assertTrue(recorder.device_found)
        self.assertEqual(run.call_args.args[0][-2:], ['-i', ''])
        run.return_value.stderr = LISTING.split('AVFoundation audio devices:')[0]
        self.assertIsNone(recorder.detect_device())
        self.assertFalse(recorder.device_found)
        self.assertIn('not found', recorder.last_error)

    @patch('audio_backup.shutil.which', return_value=None)
    @patch('audio_backup.subprocess.run', side_effect=FileNotFoundError('missing helper'))
    def test_fallback_and_listing_failure(self, run, which):
        recorder = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
        self.assertEqual(recorder.ffmpeg, '/opt/homebrew/bin/ffmpeg')
        self.assertIsNone(recorder.detect_device())
        self.assertIn('missing helper', recorder.last_error)

    def test_silence_events_and_default_no_reset(self):
        recorder = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
        with patch('audio_backup.subprocess.run') as run:
            recorder._parse_stderr('[silencedetect] silence_start: 0.0001')
            self.assertTrue(recorder.silence_alert)
            recorder._parse_stderr('[silencedetect] silence_end: 6.2 | silence_duration: 6.1999')
            self.assertFalse(recorder.silence_alert)
            run.assert_not_called()
        self.assertEqual([e['ffmpeg_seconds'] for e in recorder.silence_events], [0.0001, 6.2])
        self.assertTrue(all(e['timestamp'].endswith('+00:00') for e in recorder.silence_events))

    def test_silence_timestamps_accept_scientific_notation(self):
        recorder = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
        recorder._parse_stderr('silence_start: -2.08333e-05')
        recorder._parse_stderr('silence_end: 5.25e+01 | silence_duration: 52.5')
        self.assertEqual([e['ffmpeg_seconds'] for e in recorder.silence_events], [-2.08333e-05, 52.5])

    @patch('audio_backup.subprocess.run', return_value=Mock(stdout=COREAUDIO_DEVICES, stderr='', returncode=0))
    def test_device_reprobe_preserves_capture_error(self, run):
        recorder = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
        recorder.process = Mock()
        recorder.process_crashed = True
        recorder.last_error = 'device disconnected during capture'
        self.assertEqual(recorder.detect_device()['uid'], 'RodeMultiUID')
        self.assertEqual(recorder.last_error, 'device disconnected during capture')
        run.side_effect = OSError('device enumeration failed')
        self.assertIsNone(recorder.detect_device())
        self.assertEqual(recorder.last_error, 'device disconnected during capture')

    @patch('audio_backup.subprocess.run', return_value=Mock(returncode=0))
    def test_reset_opt_in_cooldown_and_failed_attempt(self, run):
        recorder = AudioBackupRecorder(auto_reset_coreaudio=True, capture_helper='/fake/coreaudio_capture')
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

    @patch('audio_backup.subprocess.run', return_value=Mock(stdout=COREAUDIO_DEVICES, stderr='', returncode=0))
    def test_start_coreaudio_reads_stderr_and_stop_verifies_wav(self, run):
        capture = FakeCaptureProcess()
        ffmpeg_proc = FakeProcess()
        with tempfile.TemporaryDirectory() as root, patch(
            'audio_backup.subprocess.Popen', side_effect=[capture, ffmpeg_proc]
        ) as popen:
            recorder = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
            self.assertTrue(recorder.start(Path(root) / 'take'))
            self.assertEqual(popen.call_count, 2)
            capture_cmd = popen.call_args_list[0].args[0]
            ffmpeg_cmd = popen.call_args_list[1].args[0]
            self.assertEqual(capture_cmd[:3], ['/fake/coreaudio_capture', '--device-uid', 'RodeMultiUID'])
            self.assertIn('--expected-channels', capture_cmd)
            self.assertEqual(capture_cmd[capture_cmd.index('--expected-channels') + 1], '20')
            self.assertEqual(ffmpeg_cmd[ffmpeg_cmd.index('-f') + 1], 'f32le')
            self.assertEqual(ffmpeg_cmd[ffmpeg_cmd.index('-ar') + 1], '48000')
            self.assertEqual(ffmpeg_cmd[ffmpeg_cmd.index('-ac') + 1], '20')
            self.assertEqual(ffmpeg_cmd[ffmpeg_cmd.index('-i') + 1], 'pipe:0')
            self.assertTrue(capture.stdout.closed)

            graph = ffmpeg_cmd[ffmpeg_cmd.index('-filter_complex') + 1]
            self.assertEqual(graph, '[0:a]asplit=4[a0][a1][a2][a3];'
                             '[a0]pan=stereo|c0=c0|c1=c1,silencedetect=noise=-90dB:d=5[main_mix];'
                             '[a1]pan=mono|c0=c2[mic1];[a2]pan=mono|c0=c4[mic2];'
                             '[a3]pan=mono|c0=c6[mic3]')
            stems = recorder.status()['stem_files']
            self.assertEqual(list(stems), ['main_mix', 'mic1', 'mic2', 'mic3'])
            self.assertEqual(recorder.file_path, stems['main_mix']['file_path'])
            for name, stem in stems.items():
                path = Path(stem['file_path'])
                self.assertTrue(path.name.startswith(f'rodecaster_{name}_'))
                self.assertIn(['-map', f'[{name}]', '-vn', '-ar', '48000', '-c:a', 'pcm_s24le', '-rf64', 'auto', str(path)],
                              [ffmpeg_cmd[i:i + 10] for i in range(len(ffmpeg_cmd))])
                self.assertFalse(stem['ok'])
                write_test_wav(path, duration_sec=2.0, channels=2 if name == 'main_mix' else 1)

            result = recorder.stop()
            self.assertTrue(result['ok'], result)
            self.assertEqual(result['duration_sec'], 2.0)
            self.assertEqual(result['dropped_frames'], 0)
            self.assertEqual(result['stem_files'], recorder.status()['stem_files'])
            self.assertTrue(all(stem['ok'] and stem['duration_sec'] == 2.0
                                for stem in result['stem_files'].values()))
            self.assertEqual(len(result['silence_events']), 2)
            self.assertFalse(recorder.status()['recording'])
            self.assertEqual(recorder.stop(), result)

    @patch('audio_backup.subprocess.run', return_value=Mock(stdout=COREAUDIO_DEVICES, stderr='', returncode=0))
    def test_incomplete_wav_duration_fails_stop(self, run):
        capture = FakeCaptureProcess()
        ffmpeg_proc = FakeProcess()
        with tempfile.TemporaryDirectory() as root, patch(
            'audio_backup.subprocess.Popen', side_effect=[capture, ffmpeg_proc]
        ):
            recorder = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
            self.assertTrue(recorder.start(root))
            # Simulate a 564.10-second take whose saved WAVs only captured 129.67 seconds.
            recorder._started_monotonic = 100.0
            for name, stem in recorder.status()['stem_files'].items():
                write_test_wav(stem['file_path'], duration_sec=129.67, channels=2 if name == 'main_mix' else 1)
            with patch('audio_backup.time.monotonic', return_value=664.10):
                result = recorder.stop()
            self.assertFalse(result['ok'])
            self.assertIn('incomplete', result['error'].lower())
            self.assertIn('129.67', result['error'])
            self.assertIn('564.10', result['error'])
            self.assertFalse(result['stem_files']['main_mix']['ok'])
            self.assertFalse(recorder.status()['stem_files']['main_mix']['ok'])

    @patch('audio_backup.subprocess.run', return_value=Mock(stdout=COREAUDIO_DEVICES, stderr='', returncode=0))
    def test_single_short_stem_fails_stop(self, run):
        capture = FakeCaptureProcess()
        ffmpeg_proc = FakeProcess()
        with tempfile.TemporaryDirectory() as root, patch(
            'audio_backup.subprocess.Popen', side_effect=[capture, ffmpeg_proc]
        ):
            recorder = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
            self.assertTrue(recorder.start(root))
            recorder._started_monotonic = 100.0
            for name, stem in recorder.status()['stem_files'].items():
                dur = 11.0 if name == 'mic2' else 41.2
                write_test_wav(stem['file_path'], duration_sec=dur, channels=2 if name == 'main_mix' else 1)
            with patch('audio_backup.time.monotonic', return_value=141.3):
                result = recorder.stop()
            self.assertFalse(result['ok'])
            self.assertTrue(result['stem_files']['main_mix']['ok'])
            self.assertFalse(result['stem_files']['mic2']['ok'])
            self.assertIn('mic2', result['error'])

    @patch('audio_backup.subprocess.run', return_value=Mock(stdout=COREAUDIO_DEVICES, stderr='', returncode=0))
    def test_dropped_frames_from_coreaudio_fails_stop(self, run):
        capture = FakeCaptureProcess(dropped_frames=4800)
        ffmpeg_proc = FakeProcess()
        with tempfile.TemporaryDirectory() as root, patch(
            'audio_backup.subprocess.Popen', side_effect=[capture, ffmpeg_proc]
        ):
            recorder = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
            self.assertTrue(recorder.start(root))
            for name, stem in recorder.status()['stem_files'].items():
                write_test_wav(stem['file_path'], duration_sec=2.0, channels=2 if name == 'main_mix' else 1)
            result = recorder.stop()
            self.assertFalse(result['ok'])
            self.assertEqual(result['dropped_frames'], 4800)
            self.assertIn('dropped 4800 frames', result['error'])

    @patch('audio_backup.subprocess.run', return_value=Mock(stdout=COREAUDIO_DEVICES, stderr='', returncode=0))
    def test_insufficient_channels_for_stem_map_fails_cleanly(self, run):
        with tempfile.TemporaryDirectory() as root:
            recorder = AudioBackupRecorder(
                device_match='RODECaster Pro II Main Stereo',
                split_stems=True,
                capture_helper='/fake/coreaudio_capture',
            )
            self.assertFalse(recorder.start(root))
            self.assertIn('2 input channel', recorder.last_error)
            self.assertIn('at least 7', recorder.last_error)

    @patch('audio_backup.subprocess.run', return_value=Mock(stdout=COREAUDIO_DEVICES, stderr='', returncode=0))
    def test_missing_and_empty_stems_fail_the_take(self, run):
        with tempfile.TemporaryDirectory() as root, patch(
            'audio_backup.subprocess.Popen', side_effect=[FakeCaptureProcess(), FakeProcess()]
        ):
            recorder = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
            self.assertTrue(recorder.start(root))
            stems = recorder.status()['stem_files']
            for name in ('main_mix', 'mic1'):
                write_test_wav(stems[name]['file_path'], duration_sec=2.0, channels=2 if name == 'main_mix' else 1)
            Path(stems['mic3']['file_path']).touch()
            result = recorder.stop()
            self.assertFalse(result['ok'])
            self.assertTrue(result['stem_files']['main_mix']['ok'])
            self.assertEqual(result['file_path'], stems['main_mix']['file_path'])
            for name in ('mic2', 'mic3'):
                self.assertIn(name, result['error'])
                self.assertFalse(result['stem_files'][name]['ok'])
                self.assertEqual(result['stem_files'][name]['bytes'], 0)

    @patch('audio_backup.subprocess.run', return_value=Mock(stdout=COREAUDIO_DEVICES, stderr='', returncode=0))
    def test_single_wav_capture_remains_available_and_checks_duration(self, run):
        with tempfile.TemporaryDirectory() as root, patch(
            'audio_backup.subprocess.Popen', side_effect=[FakeCaptureProcess(), FakeProcess()]
        ) as popen:
            recorder = AudioBackupRecorder(split_stems=False, capture_helper='/fake/coreaudio_capture')
            self.assertTrue(recorder.start(root))
            ffmpeg_cmd = popen.call_args_list[1].args[0]
            self.assertNotIn('-filter_complex', ffmpeg_cmd)
            self.assertIn('silencedetect=noise=-90dB:d=5', ffmpeg_cmd)
            self.assertTrue(Path(recorder.file_path).name.startswith('rodecaster_backup_'))
            recorder._started_monotonic = 100.0
            write_test_wav(recorder.file_path, duration_sec=11.8, channels=20)
            with patch('audio_backup.time.monotonic', return_value=112.0):
                result = recorder.stop()
            self.assertTrue(result['ok'], result)
            self.assertEqual(result['duration_sec'], 11.8)
            self.assertEqual(result['stem_files'], {})

    def test_rf64_wav_duration_parsing(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'big.wav'
            # 20ch 48kHz 24-bit = 2,880,000 bytes/sec; 2000s = 5.76 GB (> 4 GB RIFF limit)
            byte_rate = 20 * 48000 * 3
            data_size = 2000 * byte_rate
            ds64 = struct.pack("<4sIQQQQI", b"ds64", 28, data_size + 100, data_size, 2000 * 48000, 0, 0)
            fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 20, 48000, byte_rate, 60, 24)
            data = struct.pack("<4sI", b"data", 0xFFFFFFFF) + b"\x00" * 64
            header = struct.pack("<4sI4s", b"RF64", 0xFFFFFFFF, b"WAVE")
            path.write_bytes(header + ds64 + fmt + data)
            self.assertAlmostEqual(wav_duration_seconds(path), 2000.0, places=3)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg tools required')
    def test_real_ffmpeg_splits_20_channel_wav(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            recorder = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
            recorder._stem_paths = {name: str(root / f'{name}.wav') for name in recorder.stem_map}
            gen = subprocess.Popen(
                [recorder.ffmpeg, '-v', 'error', '-f', 'lavfi', '-i',
                 'sine=frequency=440:sample_rate=48000:duration=2',
                 '-af', 'pan=20C|c0=c0|c1=c0|c2=c0|c3=c0|c4=c0|c5=c0|c6=c0|c7=c0',
                 '-f', 'f32le', '-ar', '48000', '-ac', '20', 'pipe:1'],
                stdout=subprocess.PIPE,
            )
            subprocess.run(
                [recorder.ffmpeg, '-v', 'error', '-f', 'f32le', '-ar', '48000', '-ac', '20', '-i', 'pipe:0',
                 *recorder._output_args()],
                stdin=gen.stdout, check=True, timeout=20,
            )
            gen.stdout.close()
            gen.wait(timeout=10)
            for name, path in recorder._stem_paths.items():
                with self.subTest(stem=name):
                    self.assertAlmostEqual(wav_duration_seconds(path), 2.0, places=3)
                    probe = subprocess.run([shutil.which('ffprobe'), '-v', 'error', '-select_streams', 'a:0',
                                            '-show_entries', 'stream=channels,sample_rate,codec_name,duration',
                                            '-of', 'json', path], check=True, capture_output=True, timeout=10)
                    stream, = json.loads(probe.stdout)['streams']
                    self.assertEqual(stream['channels'], 2 if name == 'main_mix' else 1)
                    self.assertEqual(stream['sample_rate'], '48000')
                    self.assertEqual(stream['codec_name'], 'pcm_s24le')
                    self.assertAlmostEqual(float(stream['duration']), 2)

    @unittest.skipUnless(sys.platform == 'darwin' and (shutil.which('clang') or Path('/usr/bin/clang').is_file()),
                         'macOS clang required')
    @unittest.skipIf(os.environ.get("STUDIO_OFFLINE") == "1", "Physical device discovery requires supervised testing")
    def test_real_coreaudio_helper_compiles_and_lists_devices(self):
        helper = resolve_coreaudio_helper()
        completed = subprocess.run([helper, '--list-devices'], capture_output=True, text=True, timeout=5, check=True)
        devices = json.loads(completed.stdout)
        self.assertIsInstance(devices, list)
        for dev in devices:
            self.assertGreater(dev['channels'], 0)
            self.assertIn('uid', dev)
            self.assertIn('name', dev)

    def test_unexpected_exit_retains_stderr_and_is_not_success(self):
        recorder = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
        recorder.process = Mock(stderr=io.StringIO('device disconnected\n'), returncode=1)
        recorder.process.wait.return_value = 1
        recorder.process.poll.return_value = 1
        recorder._read_stderr()
        self.assertTrue(recorder.process_crashed)
        self.assertIn('device disconnected', recorder.last_error)
        with tempfile.TemporaryDirectory() as root:
            recorder.file_path = str(Path(root) / 'backup.wav')
            write_test_wav(recorder.file_path, duration_sec=2.0)
            self.assertFalse(recorder.stop()['ok'])

    def test_empty_and_corrupt_wav_fail(self):
        with tempfile.TemporaryDirectory() as root:
            recorder = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
            recorder.file_path = str(Path(root) / 'empty.wav')
            Path(recorder.file_path).write_bytes(b'W' * 44)
            self.assertFalse(recorder.stop()['ok'])

            recorder2 = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
            recorder2.file_path = str(Path(root) / 'garbage.wav')
            Path(recorder2.file_path).write_bytes(b'W' * 100)
            with patch('audio_backup._ffprobe_duration_seconds', return_value=None):
                res = recorder2.stop()
            self.assertFalse(res['ok'])
            self.assertIn('unreadable', res['error'].lower())

    def test_stop_escalates_to_sigint_terminate_and_kill(self):
        recorder = AudioBackupRecorder(backend='avfoundation')
        recorder.process = Mock(returncode=-9)
        recorder.process.poll.return_value = None
        recorder.process.wait.side_effect = [subprocess.TimeoutExpired('ffmpeg', 5)] * 3 + [-9]
        recorder.process.stdin.write.side_effect = BrokenPipeError()
        result = recorder.stop()
        recorder.process.send_signal.assert_any_call(signal.SIGINT)
        recorder.process.terminate.assert_called_once()
        recorder.process.kill.assert_called_once()
        self.assertFalse(result['ok'])

    @patch('audio_backup.subprocess.run', return_value=Mock(stdout=COREAUDIO_DEVICES, stderr='', returncode=0))
    @patch('audio_backup.subprocess.Popen', side_effect=OSError('cannot capture'))
    def test_spawn_failure_is_reported(self, popen, run):
        with tempfile.TemporaryDirectory() as root:
            recorder = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
            self.assertFalse(recorder.start(root))
            self.assertIn('cannot capture', recorder.last_error)

    def test_live_levels_maps_stem_channels_and_clipping(self):
        recorder = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
        recorder.process = Mock()
        recorder.process.poll.return_value = None
        recorder.capture_process = Mock()
        recorder.capture_process.poll.return_value = None
        peaks = [-96.0] * 20
        rms = [-96.0] * 20
        peaks[0], peaks[1] = -12.4, -13.1
        peaks[2], peaks[4], peaks[6] = -0.2, -24.5, -31.0
        rms[0], rms[1], rms[2], rms[4], rms[6] = -18.0, -19.0, -8.5, -30.0, -38.0
        recorder._update_levels({
            'elapsed_sec': 42.5,
            'dropped_frames': 0,
            'monitor_only': False,
            'peaks_db': peaks,
            'rms_db': rms,
        })
        levels = recorder.live_levels()
        self.assertTrue(levels['recording'])
        self.assertFalse(levels['stale'])
        self.assertEqual(levels['elapsed_sec'], 42.5)
        by_key = {m['key']: m for m in levels['meters']}
        self.assertEqual(list(by_key), ['main_l', 'main_r', 'mic1', 'mic2', 'mic3'])
        self.assertEqual(by_key['main_l']['peak_db'], -12.4)
        self.assertEqual(by_key['mic1']['peak_db'], -0.2)
        self.assertTrue(by_key['mic1']['clipping'])
        self.assertEqual(by_key['mic2']['peak_db'], -24.5)
        self.assertFalse(by_key['mic2']['clipping'])
        self.assertEqual(by_key['mic3']['peak_db'], -31.0)

    @patch('audio_backup.subprocess.run', return_value=Mock(stdout=COREAUDIO_DEVICES, stderr='', returncode=0))
    def test_idle_monitor_stops_cleanly_before_recording(self, run):
        mon1 = FakeCaptureProcess()
        cap = FakeCaptureProcess()
        ff = FakeProcess()
        mon2 = FakeCaptureProcess()
        with tempfile.TemporaryDirectory() as root, patch(
            'audio_backup.subprocess.Popen', side_effect=[mon1, cap, ff, mon2]
        ):
            recorder = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
            self.assertTrue(recorder.start_monitor())
            self.assertIsNotNone(recorder.monitor_process)
            self.assertTrue(recorder.start(root))
            self.assertIsNone(recorder.monitor_process)
            self.assertIn(signal.SIGTERM, mon1.signals)
            recorder.stop()
            # After recording stops, idle VU monitoring must resume cleanly on next poll.
            lv = recorder.live_levels(auto_monitor=True)
            self.assertTrue(lv['monitoring'])
            self.assertIs(recorder.monitor_process, mon2)
            recorder.stop_monitor()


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

    def test_just_in_start_failure_of_required_capture_blocks_recording(self):
        api = StartApi(starts_despite_error=True)
        bridge = bridge_with(api)
        with tempfile.TemporaryDirectory() as root:
            recorder = self.attach(bridge, root)
            recorder.start.return_value = False
            with self.assertRaisesRegex(RuntimeError, "Required audio"):
                bridge.start_recording()
            self.assertFalse(bridge.recording)
            self.assertFalse(api.recording)
            self.assertIn('USB unavailable', bridge.audio_backup_error)
            directory = recorder.start.call_args.args[0]
            self.assertEqual(directory.parent, Path(root) / 'TAKES')

    def test_audio_backup_starts_before_cameras_and_rolls_back_on_camera_failure(self):
        events = []

        class OrderedApi(StartApi):
            def start_recording(self, channel, proposed_filename=""):
                events.append(f'cam_start:{channel}')
                return super().start_recording(channel, proposed_filename)

        api = OrderedApi(starts_despite_error=True)
        bridge = bridge_with(api)
        with tempfile.TemporaryDirectory() as root:
            recorder = self.attach(bridge, root)
            recorder.start.side_effect = lambda d: events.append('audio_start') or True
            self.assertTrue(bridge.start_recording()['ok'])
            self.assertEqual(events[0], 'audio_start')
            self.assertTrue(events[1].startswith('cam_start:'))

        # If camera start fails, audio backup must be stopped cleanly in rollback.
        failing_api = StartApi(starts_despite_error=False)
        failing_bridge = bridge_with(failing_api)
        with tempfile.TemporaryDirectory() as root:
            recorder = self.attach(failing_bridge, root)
            with self.assertRaises(Exception):
                failing_bridge.start_recording()
            recorder.start.assert_called_once()
            recorder.stop.assert_called_once()

    def test_failed_restart_cannot_reuse_previous_take_success(self):
        bridge = bridge_with(StartApi(True))
        with tempfile.TemporaryDirectory() as root:
            self.attach(bridge, root)
            recorder = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
            previous = {'ok': True, 'file_path': str(Path(root) / 'previous.wav'),
                        'bytes': 100, 'silence_events': [], 'error': None}
            recorder._stop_result = previous
            recorder.file_path = previous['file_path']
            recorder.thread = Mock()
            recorder.thread.is_alive.return_value = True
            bridge.audio_backup = recorder
            bridge.audio_backup_result = previous
            with self.assertRaisesRegex(RuntimeError, "Required audio"):
                bridge.start_recording()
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
        for device, expected in [(None, False), ({'uid': 'RodeMultiUID', 'channels': 20}, True)]:
            bridge.audio_backup.detect_device.return_value = device
            self.assertEqual(bridge.prepare()['rodecaster_usb_detected'], expected)

    def test_post_record_flags_incomplete_wav_compared_to_cameras(self):
        bridge = Bridge.__new__(Bridge)
        bridge.sync_check_enabled = True
        bridge.sync_expected_fps = None
        bridge.sync_expected_sample_rate = 48000
        bridge.audio_backup_error = None
        bridge.audio_backup_result = None
        persisted = {}
        bridge._persist_runtime_state = lambda k, v: persisted.update({k: v})
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            bridge.source_root = root
            wav = str(root / 'rodecaster_main_mix.wav')
            cam1 = root / 'cam1.mov'
            cam2 = root / 'cam2.mov'
            cam3 = root / 'cam3.mov'
            job = {
                'id': 'take-short',
                'local_take_dir': str(root / 'TAKES' / 'take-short'),
                'audio_backup': {'ok': True, 'file_path': wav, 'bytes': 123456, 'error': None},
            }
            fake_report = {
                'ok': True,
                'warnings': [],
                'offsets': {},
                'files': {
                    str(cam1): {'has_video': True, 'has_audio': True, 'duration_sec': 564.10},
                    str(cam2): {'has_video': True, 'has_audio': True, 'duration_sec': 564.40},
                    str(cam3): {'has_video': True, 'has_audio': True, 'duration_sec': 564.36},
                    wav: {'has_video': False, 'has_audio': True, 'duration_sec': 129.67},
                },
            }
            with patch('v4_bridge.check_take_sync', return_value=fake_report):
                sync_summary = bridge._check_take_sync(job, [cam1, cam2, cam3])
            self.assertFalse(sync_summary['ok'])
            self.assertFalse(job['audio_backup']['ok'])
            self.assertIn('129.67s', job['audio_backup']['error'])
            self.assertIn('564.40s', job['audio_backup']['error'])
            self.assertEqual(job['audio_backup']['camera_duration_sec'], 564.4)
            self.assertFalse(bridge.audio_backup_result['ok'])
            self.assertFalse(persisted['audioBackup']['ok'])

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
        bridge.audio_backup = AudioBackupRecorder(capture_helper='/fake/coreaudio_capture')
        status = bridge._audio_backup_status()
        self.assertTrue(status['enabled'])
        self.assertFalse(status['recording'])
        self.assertTrue({'enabled', 'backend', 'recording', 'device_found', 'file_path', 'silence_alert',
                         'silence_events_count', 'dropped_frames', 'last_error', 'stem_files'} <= status.keys())


if __name__ == '__main__':
    unittest.main()
