import json
import math
import random
import shutil
import subprocess
import tempfile
import threading
import unittest
from array import array
from pathlib import Path
from unittest.mock import Mock, patch

import sync_checker
from sync_checker import check_take_sync, estimate_audio_offset_ms, probe_media
from v4_bridge import Bridge


def metadata(fps='30000/1001', rate='48000', duration='6', video=True, audio=True):
    streams = []
    if video:
        streams.append({'codec_type': 'video', 'avg_frame_rate': fps, 'r_frame_rate': fps})
    if audio:
        streams.append({'codec_type': 'audio', 'sample_rate': rate, 'channels': 2})
    return {'streams': streams, 'format': {'duration': duration}}


class ProbeTests(unittest.TestCase):
    @patch('sync_checker.subprocess.run')
    def test_fractional_fps_and_audio_parsing(self, run):
        run.return_value.stdout = json.dumps(metadata())
        result = probe_media('take.mov')
        self.assertEqual(result, {'video_fps_str': '30000/1001', 'video_fps_float': 29.97,
                                  'audio_sample_rate': 48000, 'audio_channels': 2,
                                  'duration_sec': None, 'frames': None, 'bits': None, 'has_video': True, 'has_audio': True})
        self.assertIn('-show_streams', run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs['timeout'], 30)

    @patch('sync_checker.subprocess.run')
    def test_audio_only_unknown_fps_and_duration_fallback(self, run):
        run.return_value.stdout = json.dumps(metadata(video=False))
        self.assertIsNone(probe_media('audio.wav')['video_fps_float'])
        data = metadata(fps='0/0', audio=False)
        data['streams'][0].update(r_frame_rate='25/1', duration='9.5')
        data['format']['duration'] = 'N/A'
        run.return_value.stdout = json.dumps(data)
        result = probe_media('video.mov')
        self.assertEqual(result['video_fps_float'], 25)
        self.assertFalse(result['has_audio'])
        self.assertEqual(result['duration_sec'], 9.5)

    @patch('sync_checker.subprocess.run')
    def test_attached_picture_is_not_a_video_track(self, run):
        data = metadata()
        data['streams'][0]['disposition'] = {'attached_pic': 1}
        run.return_value.stdout = json.dumps(data)
        self.assertFalse(probe_media('cover-art.mp3')['has_video'])

    @patch('sync_checker.probe_media')
    def test_fps_sample_rate_and_duration_warnings(self, probe):
        probe.side_effect = [dict(video_fps_str='25/1', video_fps_float=25, has_video=True,
                                 has_audio=True, audio_sample_rate=44100, duration_sec=6),
                             dict(video_fps_str='30/1', video_fps_float=30, has_video=True,
                                  has_audio=True, audio_sample_rate=48000, duration_sec=8.1)]
        report = check_take_sync(['a.mov', 'b.mov'], expected_fps=30)
        self.assertFalse(report['ok'])
        warnings = '\n'.join(report['warnings'])
        self.assertIn('44100', warnings)
        self.assertIn('expected 30', warnings)
        self.assertIn('Mismatched video', warnings)
        self.assertIn('2.0 seconds', warnings)

    @patch('sync_checker.probe_media')
    def test_consistent_fractional_fps_and_exact_duration_boundary(self, probe):
        info = dict(video_fps_str='30000/1001', video_fps_float=29.97, has_video=True,
                    has_audio=True, audio_sample_rate=48000, duration_sec=6)
        probe.side_effect = [info, {**info, 'duration_sec': 8}]
        self.assertTrue(check_take_sync(['a.mov', 'b.mov'], expected_fps='30000/1001')['ok'])

    @patch('sync_checker.estimate_audio_offset_ms')
    @patch('sync_checker.probe_media')
    def test_offsets_only_for_videos_with_audio(self, probe, estimate):
        video = dict(video_fps_str='25/1', video_fps_float=25, has_video=True,
                     has_audio=True, audio_sample_rate=48000, duration_sec=6)
        probe.side_effect = [video, {**video, 'has_audio': False}, {**video, 'has_video': False}]
        estimate.return_value = {'offset_ms': 120, 'offset_frames': 3, 'confidence': .95, 'status': 'ok'}
        report = check_take_sync(['a.mov', 'silent.mov'], ref_audio_path='backup.wav')
        estimate.assert_called_once_with('backup.wav', 'a.mov')
        self.assertEqual(report['offsets']['a.mov']['offset_ms'], 120)
        self.assertFalse(report['ok'])

    @patch('sync_checker.probe_media', side_effect=RuntimeError('bad media'))
    def test_bad_file_is_advisory(self, probe):
        result = check_take_sync(['broken.mov'])
        self.assertFalse(result['ok'])
        self.assertIn('bad media', result['warnings'][0])


class OffsetTests(unittest.TestCase):
    @staticmethod
    def signal():
        rng = random.Random(50)
        # Nonperiodic waveform with amplitude variations for coarse matching.
        return array('h', (int(rng.uniform(-15000, 15000) * (.2 + .8 * ((i // 300) % 7) / 6))
                           for i in range(24000)))

    @patch('sync_checker.probe_media', return_value={'video_fps_float': 25})
    def test_signed_offsets_and_frame_conversion(self, probe):
        reference = self.signal()
        for lag in (480, -480, 0):
            target = (array('h', [0] * lag) + reference if lag >= 0 else reference[-lag:])
            with self.subTest(lag=lag), patch('sync_checker._decode_audio', side_effect=[reference, target]):
                result = estimate_audio_offset_ms('reference', 'target')
            self.assertEqual(result['status'], 'ok', result)
            self.assertAlmostEqual(result['offset_ms'], lag / 4, delta=1)
            self.assertAlmostEqual(result['offset_frames'], lag / 4 * .025, delta=.025)

    def test_silence_short_audio_and_unrelated_audio_are_inconclusive(self):
        reference = self.signal()
        rng = random.Random(99)
        unrelated = array('h', (rng.randint(-10000, 10000) for _ in reference))
        for target in (array('h', [0] * len(reference)), array('h', [1] * 100), unrelated):
            with self.subTest(length=len(target)), patch('sync_checker._decode_audio', side_effect=[reference, target]), \
                    patch('sync_checker.probe_media', return_value={'video_fps_float': None}):
                result = estimate_audio_offset_ms('reference', 'target')
                self.assertNotEqual(result['status'], 'ok', result)
                self.assertLess(result['confidence'], .5)

    def test_periodic_signal_is_not_confident_sync_evidence(self):
        signal = array('h', (int(10000 * math.sin(i * 2 * math.pi / 40)) for i in range(24000)))
        with patch('sync_checker._decode_audio', side_effect=[signal, signal]), \
                patch('sync_checker.probe_media', return_value={'video_fps_float': None}):
            self.assertNotEqual(estimate_audio_offset_ms('ref', 'target')['status'], 'ok')

    @patch('sync_checker._decode_audio', side_effect=OSError('decoder unavailable'))
    def test_decode_failure_is_reported(self, decode):
        result = estimate_audio_offset_ms('ref', 'target')
        self.assertEqual(result['status'], 'error')
        self.assertIsNone(result['offset_ms'])

    @staticmethod
    def delayed_stereo_fixture(root):
        reference, delayed = root / 'ref.wav', root / 'delayed.wav'
        subprocess.run([shutil.which('ffmpeg'), '-v', 'error', '-f', 'lavfi', '-i',
                        'anoisesrc=color=pink:sample_rate=48000:duration=6:seed=12345',
                        '-ac', '2', '-c:a', 'pcm_s16le', str(reference)],
                       capture_output=True, check=True, timeout=20)
        subprocess.run([shutil.which('ffmpeg'), '-v', 'error', '-i', str(reference),
                        '-af', 'adelay=120|120', str(delayed)],
                       capture_output=True, check=True, timeout=20)
        return reference, delayed

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg tools required')
    def test_real_ffmpeg_120_ms_delay(self):
        with tempfile.TemporaryDirectory() as root:
            reference, delayed = self.delayed_stereo_fixture(Path(root))
            self.assertEqual(probe_media(reference)['audio_sample_rate'], 48000)
            result = estimate_audio_offset_ms(reference, delayed)
            self.assertEqual(result['status'], 'ok', result)
            self.assertAlmostEqual(result['offset_ms'], 120, delta=5)
            self.assertIsNone(result['offset_frames'])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg tools required')
    def test_real_ffmpeg_20_channel_reference(self):
        with tempfile.TemporaryDirectory() as root:
            reference, delayed = self.delayed_stereo_fixture(Path(root))
            multitrack = Path(root) / 'multitrack.wav'
            subprocess.run([shutil.which('ffmpeg'), '-v', 'error', '-i', str(reference),
                            '-af', 'pan=20C|c0=c0|c1=c1', '-c:a', 'pcm_s24le', str(multitrack)],
                           capture_output=True, check=True, timeout=20)
            info = probe_media(multitrack)
            self.assertEqual(info['audio_channels'], 20)
            self.assertEqual(info['audio_sample_rate'], 48000)
            result = estimate_audio_offset_ms(multitrack, delayed)
            self.assertEqual(result['status'], 'ok', result)
            self.assertAlmostEqual(result['offset_ms'], 120, delta=5)


class BridgeSyncTests(unittest.TestCase):
    def bridge(self, root):
        bridge = Bridge.__new__(Bridge)
        bridge.source_root = Path(root)
        bridge.sync_check_enabled = True
        bridge.sync_expected_fps = None
        bridge.sync_expected_sample_rate = 48000
        return bridge

    @patch('v4_bridge.check_take_sync')
    def test_report_uses_job_directory_and_reference(self, check):
        check.return_value = {'ok': True, 'warnings': [], 'files': {}, 'offsets': {}}
        with tempfile.TemporaryDirectory() as root:
            bridge = self.bridge(root)
            bridge.local_take_dir = Path(root) / 'another-take'
            directory = Path(root) / 'this-take'
            job = {'local_take_dir': str(directory),
                   'audio_backup': {'ok': True, 'file_path': 'backup.wav'}}
            result = bridge._check_take_sync(job, [Path('take.mov')])
            self.assertTrue(result['ok'])
            self.assertEqual(result['report_path'], str(directory / 'sync_report.json'))
            self.assertTrue(json.loads((directory / 'sync_report.json').read_text())['ok'])
            check.assert_called_once_with([Path('take.mov')], ref_audio_path='backup.wav',
                                          expected_fps=None, expected_sample_rate=48000)

    @patch('v4_bridge.check_take_sync', side_effect=RuntimeError('probe broke'))
    def test_checker_failure_still_saves_advisory_report(self, check):
        with tempfile.TemporaryDirectory() as root:
            bridge = self.bridge(root)
            job = {}
            result = bridge._check_take_sync(job, [Path('take.mov')])
            self.assertFalse(result['ok'])
            self.assertIn('probe broke', result['warnings'][0])
            self.assertTrue(Path(result['report_path']).exists())
            self.assertEqual(Path(result['report_path']).parent, Path(job['local_take_dir']))

    @patch('v4_bridge.check_take_sync', return_value={'ok': True, 'warnings': [], 'files': {}, 'offsets': {}})
    def test_report_write_failure_is_advisory(self, check):
        with tempfile.TemporaryDirectory() as root:
            bridge = self.bridge(root)
            with patch('pathlib.Path.write_text', side_effect=OSError('disk unavailable')):
                result = bridge._check_take_sync({}, [])
            self.assertFalse(result['ok'])
            self.assertIsNone(result['report_path'])
            self.assertIn('disk unavailable', result['warnings'][0])

    @patch('v4_bridge.check_take_sync')
    def test_disabled_check_does_not_invoke_tools(self, check):
        bridge = self.bridge('/unused')
        bridge.sync_check_enabled = False
        self.assertIsNone(bridge._check_take_sync({}, []))
        check.assert_not_called()

    def test_cancel_during_sync_is_not_overwritten_by_completion(self):
        from test_v3_bridge import OneJobQueue
        with tempfile.TemporaryDirectory() as root:
            bridge = self.bridge(root)
            master = Path(root) / 'take.mov'
            proxy = Path(root) / 'proxy.mp4'
            master.write_bytes(b'master')
            proxy.write_bytes(b'proxy')
            bridge.post_status = {'state': 'queued'}
            bridge.post_cancel_event = threading.Event()
            bridge.post_queue = OneJobQueue({'id': 'cancel', 'files': [master]})
            bridge._persist_runtime_state = Mock()
            bridge._post_progress = lambda *args, **kwargs: lambda update: None
            bridge.local_only = True
            bridge.backup_root = None
            bridge.stable_seconds, bridge.settle_timeout_seconds = 0, 1
            bridge.proxy_extensions = {'.mov'}
            bridge.proxy_working_root = bridge.source_root
            bridge.ffmpeg_path, bridge.ffprobe_path = 'ffmpeg', 'ffprobe'
            bridge.proxy_height = 1080
            bridge.proxy_video_bitrate, bridge.proxy_audio_bitrate = '10M', '192k'

            def cancel_during_check(*args, **kwargs):
                bridge.post_cancel_event.set()
                return {'ok': True, 'warnings': [], 'files': {}, 'offsets': {}}

            with patch('v4_bridge.stable_paths', return_value=[master]), \
                    patch('v4_bridge.create_proxies', return_value=[{
                        'source': str(master), 'proxy': str(proxy), 'bytes': 5, 'verified': True}]), \
                    patch('v4_bridge.check_take_sync', side_effect=cancel_during_check), \
                    patch('v4_bridge.notify_studio'):
                with self.assertRaises(StopIteration):
                    bridge._post_worker()
            self.assertEqual(bridge.post_status['state'], 'cancelled')
            receipt = bridge._persist_runtime_state.call_args.args[1]
            self.assertEqual(receipt['state'], 'cancelled')
            self.assertFalse(bridge.last_result['ok'])


class PostRecordDeliveryTests(unittest.TestCase):
    @patch("v4_bridge.check_take_sync", side_effect=RuntimeError("sync probe failed"))
    @patch("v4_bridge.copy_verified", side_effect=AssertionError("local mode must not copy masters or proxies"))
    @patch("v4_bridge.create_proxies")
    @patch("v4_bridge.stable_paths")
    def test_sync_failure_preserves_outputs_and_requires_attention(
        self, stable_paths, create_proxies, _copy_verified, sync_check
    ):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_root = root / "masters"
            proxy_root = root / "Proxies"
            source_root.mkdir()
            master = source_root / "take_Channel1.mov"
            master.write_bytes(b"master")
            proxy = proxy_root / "take_Channel1_PROXY.mp4"
            proxy.parent.mkdir()
            proxy.write_bytes(b"proxy")
            stable_paths.return_value = [master]
            create_proxies.return_value = [{
                "source": str(master),
                "proxy": str(proxy),
                "bytes": proxy.stat().st_size,
                "skipped": False,
                "verified": True,
            }]

            bridge = Bridge.__new__(Bridge)
            bridge.source_root = source_root
            bridge.delivery_root = source_root
            bridge.proxy_working_root = proxy_root
            bridge.proxy_delivery_root = proxy_root
            bridge.proxy_extensions = {".mov"}
            bridge.local_only = True
            bridge.backup_root = None
            bridge.stable_seconds = 0
            bridge.settle_timeout_seconds = 1
            bridge.post_cancel_event = threading.Event()
            bridge.ffmpeg_path = "ffmpeg"
            bridge.ffprobe_path = "ffprobe"
            bridge.proxy_height = 1080
            bridge.proxy_video_bitrate = "10M"
            bridge.proxy_audio_bitrate = "192k"
            bridge.post_status = {"state": "idle"}
            bridge.last_result = None
            bridge._post_progress = lambda *_args, **_kwargs: (lambda _update: None)
            persisted = {}
            bridge._persist_runtime_state = lambda key, value: persisted.update({key: value})

            result = bridge._process_post_job({"id": "local-job", "files": [master]})

            self.assertFalse(result["ok"])
            self.assertEqual(result["masters"][0]["destination"], str(master))
            self.assertEqual(result["proxiesDelivered"][0]["destination"], str(proxy))
            self.assertFalse(persisted["postRecordVerification"]["mastersVerified"])
            self.assertFalse(persisted["postRecordVerification"]["proxiesVerified"])
            sync_check.assert_called_once()
            self.assertEqual(bridge.post_status["state"], "attention")
            self.assertFalse(bridge.last_sync_check["ok"])
            self.assertIn("sync probe failed", bridge.last_sync_check["warnings"][0])
            self.assertTrue(Path(bridge.last_sync_check["report_path"]).is_file())


if __name__ == '__main__':
    unittest.main()
