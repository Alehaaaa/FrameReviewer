"""Frame-addressable playback of the short PCM soundtrack on Maya's Qt 5."""
import os
import struct
import wave

from ..core.qtcompat import QtCore, Signal


def pcm_wave_layout(path):
    """Return (channels, sample rate, bytes/frame, frame count, data offset)."""
    with wave.open(path, 'rb') as wav:
        channels, rate = wav.getnchannels(), wav.getframerate()
        if wav.getsampwidth() != 2 or wav.getcomptype() != 'NONE':
            raise ValueError('Expected signed 16-bit PCM')
        frames = wav.getnframes()
    size = os.path.getsize(path)
    with open(path, 'rb') as stream:
        if stream.read(4) != b'RIFF':
            raise ValueError('Expected RIFF PCM')
        stream.seek(12)
        while stream.tell() + 8 <= size:
            kind, length = struct.unpack('<4sI', stream.read(8))
            start = stream.tell()
            if kind == b'data':
                if length != frames * channels * 2 or start + length != size:
                    raise ValueError('PCM payload is not contiguous to EOF')
                return channels, rate, channels * 2, frames, start
            stream.seek(start + length + (length % 2))
    raise ValueError('No PCM audio data')


class PcmAudio(QtCore.QObject):
    # Keep a small common player interface; QMediaPlayer handles other rates
    # and formats. QFile feeds the device in C++ without a Python audio callback.
    durationChanged = Signal(int)
    is_pcm = True

    def __init__(self, path, parent=None):
        super().__init__(parent)
        from PySide2.QtMultimedia import QAudio, QAudioDeviceInfo, QAudioFormat, QAudioOutput
        self.PlayingState, self._stopped = QAudio.ActiveState, QAudio.StoppedState
        self._no_error = QAudio.NoError
        channels, self.rate, self.stride, self.frames, self.offset = pcm_wave_layout(path)
        fmt = QAudioFormat()
        fmt.setCodec('audio/pcm')
        fmt.setSampleType(QAudioFormat.SignedInt)
        fmt.setByteOrder(QAudioFormat.LittleEndian)
        fmt.setSampleRate(self.rate)
        fmt.setSampleSize(16)
        fmt.setChannelCount(channels)
        device = QAudioDeviceInfo.defaultOutputDevice()
        if device.isNull() or not device.isFormatSupported(fmt):
            raise ValueError('No supported PCM output')
        self.file = QtCore.QFile(path, self)
        if not self.file.open(QtCore.QIODevice.ReadOnly):
            raise OSError('Cannot open PCM payload')
        self.output = QAudioOutput(device, fmt, self)
        self.output.setBufferSize(self.rate * self.stride * 40 // 1000)
        self._sample = 0

    def prime(self):
        """Open the device once, outside normal playback, without playing sound."""
        volume = self.output.volume()
        self.output.setVolume(0.0)
        try:
            self.play()
            return self.output.error() == self._no_error
        finally:
            self.output.reset()
            self.output.setVolume(volume)

    def state(self):
        return self.output.state()

    def duration(self):
        return round(self.frames * 1000 / self.rate)

    def position(self):
        played = self.output.processedUSecs() if self.state() != self._stopped else 0
        return min(self.duration(), round(self._sample * 1000 / self.rate + played / 1000))

    def playbackRate(self):
        return 1.0

    def setVolume(self, percent):
        self.output.setVolume(percent / 100.0)

    def setPosition(self, ms):
        playing = self.state() == self.PlayingState
        if playing:
            self.output.reset()
        self._sample = max(0, min(self.frames, round(ms * self.rate / 1000)))
        if playing:
            self.play()

    def play(self):
        if self._sample >= self.frames or not self.file.seek(self.offset + self._sample * self.stride):
            return False
        self.output.start(self.file)
        return self.output.error() == self._no_error

    def pause(self):
        position = self.position()
        self.output.reset()
        self._sample = min(self.frames, round(position * self.rate / 1000))

    def stop(self):
        self.output.reset()
        self.file.close()
