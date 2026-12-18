"""Regression coverage for the direct FFmpeg output path (run with mayapy)."""
import shutil
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_media_environment import ROOT  # noqa: F401; registers checkout alias

try:
    from framereviewer.core.qtcompat import QtGui
    from framereviewer.exporting.controller import ExportJob
except ImportError:
    QtGui = None

from framereviewer.exporting.spec import build_specs, count_movie_frames, sequence_files


FFMPEG = shutil.which('ffmpeg')


@unittest.skipUnless(FFMPEG and QtGui, 'FFmpeg and Qt are required')
class DirectExportStreamingTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.events = []

    def make_rendered(self, name, renderer=None, **options):
        dest = self.root / name
        context = dict(path=str(dest), sequence='####' in name, start=0, count=16,
                       source_fps=24, fps=12, out_w=64, out_h=32)
        context.update(options)

        def render(index):
            image = QtGui.QImage(64, 32, QtGui.QImage.Format_ARGB32)
            image.fill(QtGui.QColor(32 + index, 80, 146, 180))
            return image

        job = ExportJob(FFMPEG, 'input.png', [], 64, 32, context,
                        frame_renderer=renderer or render)
        job.error.connect(lambda error: self.events.append(('error', error)))
        job.result.connect(lambda: self.events.append(('success',)))
        return job, dest

    def test_composite_movie_stream_is_retimed_and_verified(self):
        job, dest = self.make_rendered('result.mp4')
        job.run()
        self.assertEqual(self.events, [('success',)])
        self.assertEqual(count_movie_frames(FFMPEG, str(dest)), 8)
        self.assertFalse(list(self.root.glob('.framereviewer-export-*')))

    def test_composite_png_stream_preserves_color_and_alpha(self):
        job, dest = self.make_rendered('result.####.png')
        job.run()
        self.assertEqual(self.events, [('success',)])
        files = sequence_files(str(dest))
        self.assertEqual(len(files), 8)
        image = QtGui.QImage(files[0])
        color = image.pixelColor(10, 10)
        self.assertEqual((color.green(), color.blue(), color.alpha()), (80, 146, 180))

    def test_overwrite_sequence_keeps_unrelated_files(self):
        job, dest = self.make_rendered('result.####.png')
        unrelated = self.root / 'result.reference.png'
        unrelated.write_bytes(b'leave intact')
        stray = self.root / 'result.123.png'
        stray.write_bytes(b'not a four-digit frame')
        old = self.root / 'result.1009.png'
        old.write_bytes(b'stale numbered frame')
        job.run()
        self.assertEqual(self.events, [('success',)])
        self.assertEqual(unrelated.read_bytes(), b'leave intact')
        self.assertEqual(stray.read_bytes(), b'not a four-digit frame')
        self.assertFalse(old.exists())
        self.assertEqual(len(sequence_files(str(dest))), 8)

    def test_unapproved_sequence_collision_does_not_touch_frames(self):
        job, dest = self.make_rendered('result.####.png', overwrite=False)
        old = self.root / 'result.1001.png'
        old.write_bytes(b'existing numbered frame')
        job.run()
        self.assertEqual(self.events[0][0], 'error')
        self.assertEqual(old.read_bytes(), b'existing numbered frame')
        self.assertEqual(len(sequence_files(str(dest))), 1)

    def test_number_slot_and_overwrite_apply_only_to_the_chosen_output(self):
        folder = self.root / 'project.[v1].####.special'
        folder.mkdir()
        first, second = folder / 'review.mp4', folder / 'review.####.png'
        ctx = dict(start=0, count=8, source_fps=24, fps=24, out_w=64, out_h=32)
        movie, sequence = build_specs(ctx, [str(first),str(second)], 'src.mov',
                                      overwrite_paths=[str(first)])
        self.assertFalse(movie.sequence)
        self.assertTrue(movie.to_context()['overwrite'])
        self.assertTrue(sequence.sequence)
        self.assertFalse(sequence.to_context()['overwrite'])
        (folder / 'review.1001.png').write_bytes(b'frame')
        self.assertEqual(sequence_files(str(second)), [str(folder / 'review.1001.png')])

    def test_failure_does_not_replace_preexisting_movie(self):
        job, dest = self.make_rendered('existing.mp4', renderer=lambda _i: None)
        existing = b'preexisting output'
        dest.write_bytes(existing)
        job.run()
        self.assertEqual(self.events[0][0], 'error')
        self.assertEqual(dest.read_bytes(), existing)
        self.assertFalse(list(self.root.glob('.framereviewer-export-*')))

    def test_verification_does_not_run_on_existing_non_overwrite_output(self):
        called = []
        job, dest = self.make_rendered('existing.mp4', renderer=called.append, overwrite=False)
        dest.write_bytes(b'preexisting output')
        job.run()
        self.assertEqual(self.events[0][0], 'error')
        self.assertFalse(called)
        self.assertEqual(dest.read_bytes(), b'preexisting output')


    def test_sequence_failure_preserves_existing_frames_and_unrelated_files(self):
        job, dest = self.make_rendered('result.####.png', renderer=lambda _i: None)
        first = self.root / 'result.1001.png'
        first.write_bytes(b'old frame')
        unrelated = self.root / 'result.readme.png'
        unrelated.write_bytes(b'spare artwork')
        job.run()
        self.assertEqual(self.events[0][0], 'error')
        self.assertEqual(first.read_bytes(), b'old frame')
        self.assertEqual(unrelated.read_bytes(), b'spare artwork')
        self.assertFalse(list(self.root.glob('.framereviewer-export-*')))

    def test_verified_sequence_replaces_only_numbered_frames(self):
        job, dest = self.make_rendered('result.####.png')
        first = self.root / 'result.1001.png'
        first.write_bytes(b'old frame')
        stale = self.root / 'result.1015.png'
        stale.write_bytes(b'old extra frame')
        unrelated = self.root / 'result.readme.png'
        unrelated.write_bytes(b'spare artwork')
        job.run()
        self.assertEqual(self.events, [('success',)])
        self.assertFalse(stale.exists())
        self.assertEqual(unrelated.read_bytes(), b'spare artwork')
        self.assertEqual(len(sequence_files(str(dest))), 8)

    def test_sequence_publish_failure_rolls_back_replaced_frames(self):
        job, dest = self.make_rendered('result.####.png')
        first = self.root / 'result.1001.png'
        second = self.root / 'result.1002.png'
        first.write_bytes(b'old one')
        second.write_bytes(b'old two')
        replace = os.replace

        def fail_second(src, target):
            if Path(target) == second and Path(src).parent.name.startswith('.framereviewer-export-'):
                raise OSError('injected failure publishing second frame')
            return replace(src, target)

        with mock.patch('framereviewer.exporting.sequence_publish.os.replace', side_effect=fail_second):
            job.run()
        self.assertIn('injected failure', self.events[0][1])
        self.assertEqual(first.read_bytes(), b'old one')
        self.assertEqual(second.read_bytes(), b'old two')
        self.assertEqual(len(sequence_files(str(dest))), 2)
        self.assertFalse(list(self.root.glob('.framereviewer-export-*')))

    def test_sequence_no_overwrite_during_publication_race(self):
        job, dest = self.make_rendered('result.####.png', overwrite=False)
        first = self.root / 'result.1001.png'
        second = self.root / 'result.1002.png'
        link = os.link

        def contender(src, target, **kwargs):
            if Path(target) == second and Path(src).parent.name.startswith('.framereviewer-export-'):
                second.write_bytes(b'other writer')
            return link(src, target, **kwargs)

        with mock.patch('framereviewer.exporting.sequence_publish.os.link', side_effect=contender):
            job.run()
        self.assertEqual(self.events[0][0], 'error')
        self.assertFalse(first.exists())
        self.assertEqual(second.read_bytes(), b'other writer')
        self.assertEqual(len(sequence_files(str(dest))), 1)

    def test_incomplete_sequence_rollback_preserves_recovery_backups(self):
        from framereviewer.core.scratch import sweep_scratch
        job, _ = self.make_rendered('result.####.png')
        first = self.root / 'result.1001.png'
        second = self.root / 'result.1002.png'
        first.write_bytes(b'old one')
        second.write_bytes(b'old two')
        replace = os.replace

        def publication_or_restore_failure(src, target):
            if Path(target) == second or Path(src).parent.name == 'previous':
                raise PermissionError('injected publication and rollback failure')
            return replace(src, target)

        with mock.patch('framereviewer.exporting.sequence_publish.os.replace',
                        side_effect=publication_or_restore_failure):
            job.run()
        self.assertIn('Incomplete sequence rollback', self.events[0][1])
        retained, = self.root.glob('.framereviewer-export-*')
        self.assertEqual((retained / 'previous' / first.name).read_bytes(), b'old one')
        self.assertEqual(sweep_scratch(str(self.root), min_age=0), 0)
        self.assertTrue(retained.exists())


    def test_queue_keeps_recovery_error_visible_after_user_cancel(self):
        from types import SimpleNamespace
        from framereviewer.core.qtcompat import QtCore, Signal
        from framereviewer.exporting.queue import ExportQueue

        class Job(QtCore.QObject):
            progress = Signal(int)
            error = Signal(str)
            finished = Signal()

            def start(self):
                pass

            def requestInterruption(self):
                pass

            def stop_now(self):
                pass

        q = ExportQueue()
        messages = []
        q.failed.connect(lambda *args: messages.append(args))
        spec = SimpleNamespace(path='temporary sequence')
        for message in ('Incomplete sequence rollback: recovery kept', None):
            job = Job()
            q.start([spec], lambda _spec: job)
            q.cancel()
            if message:
                job.error.emit(message)
            job.finished.emit()
        self.assertEqual(messages, [
            ('Incomplete sequence rollback: recovery kept', (), False),
            ('Export cancelled', (), True),
        ])
