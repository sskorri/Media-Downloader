import json
import shutil
import struct
import subprocess
import tempfile
import unittest
from concurrent.futures import CancelledError
from pathlib import Path
from threading import Event

from src.conversion.audio import convert_video_to_audio, probe_audio_tracks


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg and ffprobe")
class AudioConversionTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.destination = self.work / "Converted"

    @staticmethod
    def ffmpeg(*args):
        return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *args],
                              stdout=subprocess.PIPE, check=True).stdout

    def video(self, filename, video_codec, audio_codec=None, second_track=False, mark_default=True):
        path = self.work / filename
        args = ["-f", "lavfi", "-i", "color=size=48x32:rate=8:duration=0.5"]
        if audio_codec:
            args.extend(["-f", "lavfi", "-i", "sine=frequency=440:duration=0.5"])
        if second_track:
            args.extend(["-f", "lavfi", "-i", "sine=frequency=880:duration=0.5"])
        args.extend(["-map", "0:v", "-c:v", video_codec])
        if audio_codec:
            args.extend(["-map", "1:a", "-c:a", audio_codec])
        if second_track:
            args.extend(["-map", "2:a", "-disposition:a:0", "0",
                         "-disposition:a:1", "default" if mark_default else "0",
                         "-metadata:s:a:0", "language=eng", "-metadata:s:a:0", "title=Main",
                         "-metadata:s:a:1", "title=Commentary"])
        self.ffmpeg(*args, str(path))
        return path

    @staticmethod
    def packets(path):
        raw = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "a:0",
                                       "-show_packets", "-show_data_hash", "sha256",
                                       "-show_entries", "packet=data_hash", "-of", "json", str(path)])
        return [packet["data_hash"] for packet in json.loads(raw)["packets"]]

    def assert_audio(self, path, codec, frequency):
        raw = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name",
                                      "-of", "json", str(path)])
        self.assertEqual([s["codec_name"] for s in json.loads(raw)["streams"]], [codec])
        audio = self.ffmpeg("-i", str(path), "-ar", "8000", "-ac", "1", "-f", "s16le", "pipe:1")
        samples = [s for (s,) in struct.iter_unpack("<h", audio)][800:2400]
        self.assertEqual(len(samples), 1600)
        crossings = sum(a <= 0 < b for a, b in zip(samples, samples[1:]))
        self.assertAlmostEqual(crossings / (len(samples) / 8000), frequency, delta=10)

    def test_copy_keeps_original_packets_and_creates_numbered_files(self):
        for ext, vcodec, acodec, suffix in (("mp4", "mpeg4", "aac", ".m4a"),
                                             ("webm", "libvpx-vp9", "libopus", ".opus")):
            with self.subTest(extension=ext):
                source = self.video(f"selected {ext}.{ext}", vcodec, acodec)
                source_packets = self.packets(source)
                self.assertTrue(source_packets)
                for i in range(2):
                    result = convert_video_to_audio(source, self.destination)
                    self.assertEqual(result.name, source.stem + (" (2)" if i else "") + suffix)
                    self.assertEqual(self.packets(result), source_packets)

    def test_lookup_and_each_output_select_the_requested_track(self):
        source = self.video("languages.mkv", "ffv1", "flac", second_track=True)
        tracks = probe_audio_tracks(source)
        self.assertEqual([(t["index"], t["default"]) for t in tracks], [(1, False), (2, True)])
        self.assertIn("eng", tracks[0]["label"])
        self.assertIn("Commentary", tracks[1]["label"])
        for mode, codec in (("original", "flac"), ("mp3", "mp3"), ("wav", "pcm_s24le")):
            with self.subTest(mode=mode):
                default = convert_video_to_audio(source, self.destination, mode)
                self.assert_audio(default, codec, 880)
                override = convert_video_to_audio(source, self.destination, mode, track=tracks[0]["index"])
                self.assert_audio(override, codec, 440)

    def test_unmarked_tracks_use_first_and_stale_selection_is_rejected(self):
        source = self.video("unmarked.mkv", "ffv1", "flac", second_track=True, mark_default=False)
        self.assertFalse(any(t["default"] for t in probe_audio_tracks(source)))
        with self.assertRaisesRegex(ValueError, "does not exist"):
            convert_video_to_audio(source, self.destination, track=0)
        self.assertFalse(self.destination.exists())
        self.assert_audio(convert_video_to_audio(source, self.destination), "flac", 440)

    def test_mp3_quality_changes_encoded_size_and_preserves_default(self):
        source = self.work / "noise.mkv"
        self.ffmpeg("-f", "lavfi", "-i", "anoisesrc=duration=1:sample_rate=44100:seed=1234",
                    "-c:a", "flac", str(source))
        highest = convert_video_to_audio(source, self.destination, "mp3", mp3_quality=0)
        lowest = convert_video_to_audio(source, self.destination, "mp3", mp3_quality=9)
        self.assertGreater(highest.stat().st_size, lowest.stat().st_size)
        default = convert_video_to_audio(source, self.destination, "mp3")
        level_two = convert_video_to_audio(source, self.destination, "mp3", mp3_quality=2)
        self.assertEqual(self.packets(default), self.packets(level_two))

    def test_pcm_depths_and_incompatible_options(self):
        source = self.video("depth.mkv", "ffv1", "flac")
        for depth in (16, 24, 32):
            with self.subTest(depth=depth):
                wav = convert_video_to_audio(source, self.destination, "wav", wav_depth=depth)
                self.assert_audio(wav, f"pcm_s{depth}le", 440)
        for mode, options in (("original", {"mp3_quality": 2}), ("original", {"wav_depth": 24}),
                              ("mp3", {"wav_depth": 16}), ("wav", {"mp3_quality": 4}),
                              ("mp3", {"mp3_quality": -1}), ("mp3", {"mp3_quality": 10}),
                              ("mp3", {"mp3_quality": True}), ("wav", {"wav_depth": 12}),
                              ("wav", {"wav_depth": 16.0})):
            with self.subTest(mode=mode, options=options), self.assertRaises(ValueError):
                convert_video_to_audio(source, self.destination, mode, **options)
        self.assertEqual(len(list(self.destination.iterdir())), 3)

    def test_silent_invalid_and_unsupported_copy_are_reported_without_output(self):
        silent = self.video("silent.mov", "mpeg4")
        self.assertEqual(probe_audio_tracks(silent), [])
        with self.assertRaisesRegex(ValueError, "no audio tracks"):
            convert_video_to_audio(silent, self.destination)
        invalid = self.work / "invalid.mp4"
        invalid.write_bytes(b"invalid")
        with self.assertRaises(ValueError):
            probe_audio_tracks(invalid)
        unusual = self.video("unusual.mkv", "ffv1", "tta")
        with self.assertRaisesRegex(ValueError, "copying tta"):
            convert_video_to_audio(unusual, self.destination, "original")
        self.assertFalse(self.destination.exists())

    def test_cancel_preserves_completed_output_and_cleans_temporary_files(self):
        source = self.video("cancel.mov", "mpeg4", "aac")
        self.destination.mkdir()
        existing = self.destination / "cancel.mp3"
        existing.write_bytes(b"previous export")
        event = Event()
        with self.assertRaises(CancelledError):
            convert_video_to_audio(source, self.destination, "mp3", cancel=event, progress=lambda _: event.set())
        self.assertEqual(existing.read_bytes(), b"previous export")
        self.assertEqual(list(self.destination.iterdir()), [existing])
