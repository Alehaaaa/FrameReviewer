# -*- coding: utf-8 -*-
"""Regression coverage for Maya/DCC environment leakage into media subprocesses.

These smoke tests are Qt-free and use a tiny executable ffprobe substitute.
They verify subprocess isolation, not codec correctness or Maya integration.
"""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
if 'framereviewer' not in sys.modules:
    package_spec = importlib.util.spec_from_file_location(
        'framereviewer', ROOT / '__init__.py',
        submodule_search_locations=[str(ROOT)])
    package = importlib.util.module_from_spec(package_spec)
    sys.modules['framereviewer'] = package
    package_spec.loader.exec_module(package)

from framereviewer.media.ffmpeg import media_environment
from framereviewer.exporting.spec import verify_output


# An executable stand-in lets us assert the *actual* subprocess environment.
PROBE = """#!/usr/bin/env python3
import json
import os
import sys

blocked = ('LD_LIBRARY_PATH', 'LD_PRELOAD', 'LD_AUDIT',
           'PYTHONHOME', 'PYTHONPATH', 'QT_PLUGIN_PATH')
if any(name in os.environ for name in blocked):
    print('DCC environment leaked into ffprobe', file=sys.stderr)
    sys.exit(91)
if '-show_frames' in sys.argv:
    print(json.dumps({'frames': [{'pts': 0, 'nb_samples': 16}]}))
elif any('codec_type,codec_name,sample_fmt' in item for item in sys.argv):
    print(json.dumps({'streams': [{
        'index': 0, 'codec_type': 'audio', 'codec_name': 'pcm_s16le',
        'sample_fmt': 's16', 'sample_rate': '48000', 'channels': 2,
        'time_base': '1/48000', 'start_pts': 0, 'start_time': '0',
        'duration_ts': 16
    }]}))
else:
    print(json.dumps({'streams': [{
        'width': 32, 'height': 18, 'codec_name': 'h264',
        'pix_fmt': 'yuv420p', 'avg_frame_rate': '24/1',
        'nb_read_frames': '4'
    }], 'format': {'duration': '0.166667'}}))
"""


class MediaEnvironmentRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.ffprobe = self.path / 'ffprobe'
        self.ffprobe.write_text(PROBE, encoding='utf-8')
        self.ffprobe.chmod(0o755)
        self.poison = mock.patch.dict(os.environ, {
            'LD_LIBRARY_PATH': '/broken/maya/libraries',
            'LD_PRELOAD': '/broken/maya/libstdc++.so',
            'PYTHONHOME': '/broken/maya/python',
            'PYTHONPATH': '/broken/maya/modules',
            'QT_PLUGIN_PATH': '/broken/maya/plugins',
            'UNRELATED_TEST_MARKER': 'preserved',
        })
        self.poison.start()
        self.addCleanup(self.poison.stop)

    def test_media_environment_removes_only_studio_library_paths(self):
        env = media_environment()
        for name in ('LD_LIBRARY_PATH', 'LD_PRELOAD', 'PYTHONHOME',
                     'PYTHONPATH', 'QT_PLUGIN_PATH'):
            self.assertNotIn(name, env)
        self.assertEqual(env['UNRELATED_TEST_MARKER'], 'preserved')

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg is required')
    def test_verify_output_counts_frames_outside_maya_env(self):
        movie = self.path / 'real.mp4'
        command = [
            shutil.which('ffmpeg'), '-hide_banner', '-loglevel', 'error', '-y',
            '-f', 'lavfi', '-i', 'color=c=black:s=32x18:r=24',
            '-frames:v', '4', '-c:v', 'mpeg4', '-pix_fmt', 'yuv420p',
            str(movie),
        ]
        encode = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=30, env=media_environment())
        self.assertEqual(encode.returncode, 0, encode.stderr.decode('utf-8', 'replace'))
        spec = types.SimpleNamespace(sequence=False, path=str(movie), output_frames=4)
        result = verify_output(spec, ffmpeg=shutil.which('ffmpeg'))
        self.assertEqual(result['frames'], 4)

if __name__ == '__main__':
    unittest.main()
