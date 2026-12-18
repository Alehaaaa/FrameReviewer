"""Scratch lease regression tests without Maya or Qt initialization."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from test_media_environment import ROOT
from framereviewer.core import scratch


class ScratchOwnershipTests(unittest.TestCase):
    def setUp(self):
        main = tempfile.TemporaryDirectory()
        self.addCleanup(main.cleanup)
        self.root = Path(main.name)
        replacement = mock.patch.object(tempfile, 'tempdir', main.name)
        replacement.start()
        self.addCleanup(replacement.stop)
        startup = mock.patch.object(scratch, '_sweeper', None)
        startup.start()
        self.addCleanup(startup.stop)

    def test_normal_cleanup_leaves_saved_media_alone(self):
        clip = self.root / 'saved.mov'
        clip.write_bytes(b'original')
        with scratch.ScratchDirectory('anchors') as path:
            anchor = Path(path) / '12.jpg'
            anchor.write_bytes(b'preview')
            self.assertTrue(anchor.exists())
        self.assertFalse(Path(path).exists())
        self.assertEqual(clip.read_bytes(), b'original')

    def test_live_lease_and_hard_crash_recovery(self):
        proc = subprocess.Popen([sys.executable, '-u', '-c', '''
import importlib.util
import sys
from pathlib import Path
import tempfile
tempfile.tempdir = sys.argv[1]
module = importlib.util.spec_from_file_location('scratch_test_worker', sys.argv[2])
scratch = importlib.util.module_from_spec(module)
module.loader.exec_module(scratch)
lease = scratch.ScratchDirectory('anchors')
(Path(lease.path) / '12.jpg').write_bytes(b'payload')
print(lease.path, flush=True)
sys.stdin.read()
''', str(self.root), str(ROOT / 'core' / 'scratch.py')], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.stderr.close)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.stdin.close)
        def stop():
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
        self.addCleanup(stop)
        owned = Path(proc.stdout.readline().strip())
        self.assertTrue((owned / '12.jpg').exists())
        self.assertEqual(scratch.sweep_scratch(min_age=0), 0)
        self.assertTrue(owned.exists())
        stop()
        self.assertEqual(scratch.sweep_scratch(min_age=0), 1)
        self.assertFalse(owned.exists())

    @unittest.skipUnless(os.name == 'posix', 'POSIX subprocess descriptor inheritance')
    def test_orphan_encoder_inherits_stage_lease_until_it_exits(self):
        stop_file = self.root / 'exit-helper'
        self.addCleanup(stop_file.touch)
        code = """
import importlib.util
import subprocess
import sys
import time
module = importlib.util.spec_from_file_location('scratch_test_worker', sys.argv[3])
scratch = importlib.util.module_from_spec(module)
module.loader.exec_module(scratch)
stage = scratch.ScratchDirectory('export', parent=sys.argv[1])
child = subprocess.Popen(
    [sys.executable, '-c', 'import os,sys,time; '
     'stop=sys.argv[1]; '
     'deadline=time.monotonic()+10; '
     'exec("while not os.path.exists(stop) and time.monotonic()<deadline: time.sleep(.02)")',
     sys.argv[2]],
    pass_fds=(stage.lease_fd,), stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print(stage.path, flush=True)
sys.stdin.read()
"""
        proc = subprocess.Popen(
            [sys.executable, '-u', '-c', code, str(self.root), str(stop_file),
             str(ROOT / 'core' / 'scratch.py')],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            output = proc.stdout.readline().strip()
            self.assertTrue(output, 'The scratch lease helper did not start.')
            path = Path(output)
            self.assertTrue(path.is_dir())
            proc.kill()
            proc.wait(timeout=10)
            self.assertEqual(scratch.sweep_scratch(str(self.root), min_age=0), 0)
            self.assertTrue(path.exists())
            stop_file.touch()
            deadline = time.monotonic() + 5.0
            while path.exists() and time.monotonic() < deadline:
                scratch.sweep_scratch(str(self.root), min_age=0)
                time.sleep(.02)
            self.assertFalse(path.exists())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
            proc.stdout.close()
            proc.stdin.close()

    def test_sweep_ignores_unmarked_old_names_and_symlinks(self):
        safe = self.root / 'originals'
        safe.mkdir()
        (safe / 'source.jpg').write_bytes(b'potential review source')
        root = Path(scratch._root())
        generic = root / '.framereviewer-anchors-12345678'
        generic.mkdir()
        (generic / 'real-review.jpg').touch()
        legacy = self.root / 'framereviewer_playblast_12345678'
        legacy.mkdir()
        try:
            (root / '.framereviewer-anchors-87654321').symlink_to(safe, target_is_directory=True)
            (generic / scratch._MARKER).symlink_to(safe / 'source.jpg')
        except OSError:
            pass  # Some Windows hosts forbid non-admin symlinks.
        self.assertEqual(scratch.sweep_scratch(min_age=0), 0)
        self.assertTrue(legacy.exists() and generic.exists() and safe.exists())
        self.assertEqual((safe / 'source.jpg').read_bytes(), b'potential review source')

    def test_open_runs_sweep_off_the_calling_thread(self):
        started = threading.Event()
        called = []
        def check(**_):
            called.append(threading.current_thread())
            started.set()
        with mock.patch.object(scratch, 'sweep_scratch', check), \
                mock.patch.object(scratch, '_STARTUP_AGE', .04):
            scratch.start_scratch_sweep()
            self.assertTrue(started.wait(5))
            same = scratch._sweeper
            scratch.start_scratch_sweep()
            self.assertIs(scratch._sweeper, same)
            scratch._sweeper.join(5)
        self.assertEqual(len(called), 2)
        self.assertTrue(all(thread is not threading.current_thread() for thread in called))

    def test_delayed_sweep_reaps_crashed_owner_after_immediate_open(self):
        lost = scratch.ScratchDirectory('anchors')
        path = Path(lost.path)
        (path / 'frame.jpg').write_bytes(b'unneeded')
        lost._lease.close()
        with mock.patch.object(scratch, '_STARTUP_AGE', .10):
            scratch.start_scratch_sweep()
            self.assertTrue(path.exists())
            scratch._sweeper.join(5)
        self.assertFalse(path.exists())

    def test_destination_cleanup_preserves_active_or_recent_writes(self):
        output = self.root / 'movies'
        output.mkdir()
        saved = output / 'saved.mp4'
        saved.write_bytes(b'published')
        stage = scratch.ScratchDirectory('export', parent=str(output))
        # Verify output staging remains on the destination volume/inside its directory.
        path = Path(stage.path)
        self.assertEqual(path.parent.resolve(), output.resolve())
        data = path / 'unfinished.mp4'
        data.write_bytes(b'incomplete')
        self.assertEqual(scratch.sweep_scratch(str(output), min_age=0), 0)
        # Releasing the OS file descriptor models a process exit without cleanup.
        stage._lease.close()
        self.assertEqual(scratch.sweep_scratch(str(output)), 0)
        old = time.time() - 3600
        for file in (path, path / scratch._MARKER):
            os.utime(file, (old, old))
        self.assertEqual(scratch.sweep_scratch(str(output)), 0)
        os.utime(data, (old, old))
        self.assertEqual(scratch.sweep_scratch(str(output)), 1)
        self.assertEqual(saved.read_bytes(), b'published')

    def test_failed_cleanup_keeps_marker_until_next_sweep(self):
        stage = scratch.ScratchDirectory('anchors')
        path = Path(stage.path)
        (path / 'frames').mkdir()
        with mock.patch.object(scratch.shutil, 'rmtree', side_effect=PermissionError()):
            stage.close()
        self.assertTrue((path / scratch._MARKER).is_file())
        self.assertEqual(scratch.sweep_scratch(min_age=0), 1)
        self.assertFalse(path.exists())
