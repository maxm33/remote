import logging
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from twitch_live_organizer.organizer_core import download_watcher
from twitch_live_organizer.organizer_core.file_organizer import FileOrganizer
from twitch_live_organizer.organizer_core.twitch_api import (
    PendingDownload,
    load_archive_state,
    save_archive_state,
)


class TwitchStub:
    def __init__(self, *_args):
        pass

    def user_id_by_login(self, _login):
        return "channel-id"

    def archived_videos(self, _user_id, known_video_id=None):
        return [{"id": known_video_id or "video-1"}]


class DownloadWatcherTests(unittest.TestCase):
    def test_archive_check_waits_for_shared_activity_lock(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "archive-state.json"
            activity_lock = threading.Lock()
            activity_lock.acquire()
            archive_checked = threading.Event()
            stop_event = threading.Event()

            class ArchiveCheckTwitchStub:
                def __init__(self, *_args):
                    pass

                def user_id_by_login(self, _login):
                    self.assert_lock_held()
                    return "channel-id"

                def archived_videos(self, _user_id, known_video_id=None):
                    self.assert_lock_held()
                    archive_checked.set()
                    stop_event.set()
                    return []

                @staticmethod
                def assert_lock_held():
                    if not activity_lock.locked():
                        raise AssertionError("archive check did not hold activity lock")

            resume_event = threading.Event()
            resume_event.set()
            logger = logging.getLogger("test-archive-activity-lock")
            logger.addHandler(logging.NullHandler())

            def run_watcher():
                with mock.patch.object(
                    download_watcher, "TwitchClient", ArchiveCheckTwitchStub
                ):
                    download_watcher.watch(
                        stop_event,
                        resume_event,
                        activity_lock=activity_lock,
                        client_id="client",
                        client_secret="secret",
                        channel_login="channel",
                        download_directory=root / "staging",
                        output_root=root / "output",
                        category_to_directory={"Game": "Games"},
                        archive_state_path=state_path,
                        logger=logger,
                    )

            watcher = threading.Thread(target=run_watcher)
            watcher.start()
            try:
                self.assertFalse(archive_checked.wait(timeout=0.1))
            finally:
                activity_lock.release()
            self.assertTrue(archive_checked.wait(timeout=2))
            watcher.join(timeout=2)
            self.assertFalse(watcher.is_alive())

    def test_unmatched_new_vod_advances_marker_without_downloading(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "archive-state.json"
            save_archive_state(state_path, "video-1", [])

            class UnmatchedVideoTwitchStub:
                def __init__(self, *_args):
                    pass

                def user_id_by_login(self, _login):
                    return "channel-id"

                def archived_videos(self, _user_id, known_video_id=None):
                    return [
                        {
                            "id": "video-2",
                            "title": "Uncategorized stream",
                        },
                        {"id": known_video_id, "title": "Game"},
                    ]

            class StopAfterWait:
                stopped = False

                def is_set(self):
                    return self.stopped

                def wait(self, _timeout=None):
                    self.stopped = True
                    return True

            stop_event = StopAfterWait()
            resume_event = threading.Event()
            resume_event.set()
            logger = logging.getLogger("test-unmatched-new-vod")
            logger.addHandler(logging.NullHandler())

            with mock.patch.object(
                download_watcher, "TwitchClient", UnmatchedVideoTwitchStub
            ), mock.patch.object(
                download_watcher, "download_archive_video"
            ) as download_mock:
                download_watcher.watch(
                    stop_event,
                    resume_event,
                    client_id="client",
                    client_secret="secret",
                    channel_login="channel",
                    download_directory=root / "staging",
                    output_root=root / "output",
                    category_to_directory={"Game": "Games"},
                    archive_state_path=state_path,
                    logger=logger,
                )

            self.assertFalse(download_mock.called)
            self.assertEqual(load_archive_state(state_path), (True, "video-2", []))

    def test_null_archive_marker_resets_to_latest_without_downloading(self):
        class MissingMarkerTwitchStub:
            def __init__(self, *_args):
                pass

            def user_id_by_login(self, _login):
                return "channel-id"

            def archived_videos(self, _user_id, known_video_id=None):
                return [
                    {"id": "newest-video", "title": "Game newest"},
                    {"id": "oldest-video", "title": "Game oldest"},
                ]

        class StopAfterWait:
            def __init__(self):
                self.stopped = False

            def is_set(self):
                return self.stopped

            def wait(self, _timeout=None):
                self.stopped = True
                return True

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "archive-state.json"
            save_archive_state(state_path, None, [])
            resume_event = threading.Event()
            resume_event.set()
            logger = logging.getLogger("test-null-archive-marker")
            logger.addHandler(logging.NullHandler())

            with mock.patch.object(
                download_watcher, "TwitchClient", MissingMarkerTwitchStub
            ), mock.patch.object(
                download_watcher, "download_archive_video"
            ) as download_mock:
                download_watcher.watch(
                    StopAfterWait(),
                    resume_event,
                    client_id="client",
                    client_secret="secret",
                    channel_login="channel",
                    download_directory=root / "staging",
                    output_root=root / "output",
                    category_to_directory={"Game": "Games"},
                    archive_state_path=state_path,
                    logger=logger,
                )

            self.assertFalse(download_mock.called)
            self.assertEqual(
                load_archive_state(state_path)[:2], (True, "newest-video")
            )

    def test_missing_archive_marker_downloads_only_vods_not_in_history(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "archive-state.json"
            ids_path = root / "downloaded-vod-ids.txt"
            save_archive_state(state_path, "deleted-marker", [])
            ids_path.write_text("newest-video\n", encoding="utf-8")
            downloaded_ids = []
            archive_queries = []

            class MissingMarkerTwitchStub:
                def __init__(self, *_args):
                    pass

                def user_id_by_login(self, _login):
                    return "channel-id"

                def archived_videos(self, _user_id, known_video_id=None):
                    archive_queries.append(known_video_id)
                    return [
                        {"id": "newest-video", "title": "Game newest"},
                        {"id": "middle-video", "title": "Game middle"},
                        {"id": "oldest-video", "title": "Game oldest"},
                    ]

            class StopAfterWait:
                def __init__(self):
                    self.stopped = False

                def is_set(self):
                    return self.stopped

                def wait(self, _timeout=None):
                    self.stopped = True
                    return True

            def download(video, _stop_event, _resume_event, directory, _logger,
                         on_download, output_title=None):
                downloaded_ids.append(video["id"])
                path = directory / "{}-{}.mp4".format(
                    video["id"], output_title
                )
                path.write_bytes(b"video")
                on_download(video["id"], path)
                return [path]

            resume_event = threading.Event()
            resume_event.set()
            logger = logging.getLogger("test-missing-marker-download-history")
            logger.addHandler(logging.NullHandler())

            with mock.patch.object(
                download_watcher,
                "TwitchClient",
                MissingMarkerTwitchStub,
            ), mock.patch.object(
                download_watcher,
                "download_archive_video",
                side_effect=download,
            ):
                download_watcher.watch(
                    StopAfterWait(),
                    resume_event,
                    client_id="client",
                    client_secret="secret",
                    channel_login="channel",
                    download_directory=root / "staging",
                    output_root=root / "output",
                    category_to_directory={"Game": "Games"},
                    archive_state_path=state_path,
                    logger=logger,
                )

            self.assertEqual(archive_queries, ["deleted-marker"])
            self.assertEqual(downloaded_ids, ["oldest-video", "middle-video"])
            self.assertEqual(
                ids_path.read_text(encoding="utf-8").splitlines(),
                ["newest-video", "oldest-video", "middle-video"],
            )
            initialized, last_video_id, pending_downloads = load_archive_state(
                state_path
            )
            self.assertTrue(initialized)
            self.assertEqual(last_video_id, "newest-video")
            self.assertEqual(
                [pending.video_id for pending in pending_downloads],
                ["oldest-video", "middle-video"],
            )

    def test_missing_pending_output_is_redownloaded_without_rolling_back_marker(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "archive-state.json"
            staging_directory = root / "staging"
            missing_path = staging_directory / "video-2-Games.mp4"
            save_archive_state(
                state_path,
                "video-3",
                [PendingDownload("video-2", missing_path)],
            )
            archive_queries = []

            class MissingOutputTwitchStub:
                def __init__(self, *_args):
                    pass

                def user_id_by_login(self, _login):
                    return "channel-id"

                def archived_videos(self, _user_id, known_video_id=None):
                    archive_queries.append(known_video_id)
                    return [{"id": "video-2", "title": "Game stream"}]

            class StopAfterWait:
                stopped = False

                def is_set(self):
                    return self.stopped

                def wait(self, _timeout=None):
                    self.stopped = True
                    return True

            def download(video, _stop_event, _resume_event, directory, _logger,
                         on_download, output_title=None):
                path = directory / "{}-{}.mp4".format(
                    video["id"], output_title
                )
                path.write_bytes(b"video")
                on_download(video["id"], path)
                return [path]

            stop_event = StopAfterWait()
            resume_event = threading.Event()
            resume_event.set()
            logger = logging.getLogger("test-missing-pending-output")
            logger.addHandler(logging.NullHandler())

            with mock.patch.object(
                download_watcher, "TwitchClient", MissingOutputTwitchStub
            ), mock.patch.object(
                download_watcher,
                "download_archive_video",
                side_effect=download,
            ) as download_mock:
                download_watcher.watch(
                    stop_event,
                    resume_event,
                    client_id="client",
                    client_secret="secret",
                    channel_login="channel",
                    download_directory=staging_directory,
                    output_root=root / "output",
                    category_to_directory={"Game": "Games"},
                    archive_state_path=state_path,
                    logger=logger,
                )

            self.assertEqual(archive_queries, ["video-2"])
            self.assertEqual(download_mock.call_args.args[0]["id"], "video-2")
            self.assertEqual(download_mock.call_args.kwargs["output_title"], "Games")
            initialized, last_video_id, pending_downloads = load_archive_state(
                state_path
            )
            self.assertTrue(initialized)
            self.assertEqual(last_video_id, "video-3")
            self.assertEqual(len(pending_downloads), 1)
            self.assertEqual(pending_downloads[0].video_id, "video-2")
            self.assertTrue(pending_downloads[0].path.is_file())
            self.assertEqual(
                (root / "downloaded-vod-ids.txt").read_text(encoding="utf-8"),
                "video-2\n",
            )

    def test_matched_vod_uses_destination_directory_as_download_title(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_path = root / "archive-state.json"
            save_archive_state(state_path, "1001", [])

            class MatchedVideoTwitchStub:
                def __init__(self, *_args):
                    pass

                def user_id_by_login(self, _login):
                    return "channel-id"

                def archived_videos(self, _user_id, known_video_id=None):
                    return [
                        {"id": "1002", "title": "Indiemaking stream"},
                        {"id": known_video_id, "title": "Older stream"},
                    ]

            class StopAfterWait:
                stopped = False

                def is_set(self):
                    return self.stopped

                def wait(self, _timeout=None):
                    self.stopped = True
                    return True

            stop_event = StopAfterWait()
            resume_event = threading.Event()
            resume_event.set()
            logger = logging.getLogger("test-matched-vod-title")
            logger.addHandler(logging.NullHandler())

            with mock.patch.object(
                download_watcher, "TwitchClient", MatchedVideoTwitchStub
            ), mock.patch.object(
                download_watcher,
                "download_archive_video",
                return_value=[root / "1002-Indie Making.mp4"],
            ) as download_mock:
                download_watcher.watch(
                    stop_event,
                    resume_event,
                    client_id="client",
                    client_secret="secret",
                    channel_login="channel",
                    download_directory=root / "staging",
                    output_root=root / "output",
                    category_to_directory={"Indiemaking": "Indie Making"},
                    archive_state_path=state_path,
                    logger=logger,
                )

            self.assertEqual(
                download_mock.call_args.kwargs["output_title"], "Indie Making"
            )

    def test_prepares_hidden_download_directory(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            staging_directory = Path(temporary_directory) / "staging"

            prepared_directory = download_watcher._prepare_download_directory(
                staging_directory
            )

            self.assertEqual(prepared_directory, staging_directory)
            self.assertTrue(staging_directory.is_dir())
            if sys.platform == "win32":
                self.assertTrue(
                    staging_directory.stat().st_file_attributes & 0x2
                )

    def test_pending_paths_must_be_mp4s_in_the_staging_directory(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            staging_directory = root / "staging"
            staging_directory.mkdir()
            outside_path = root / "other.mp4"

            with self.assertRaises(RuntimeError):
                download_watcher._validated_download_path(
                    outside_path, staging_directory
                )

    def test_completed_output_hook_reports_final_mp4(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            staging_directory = Path(temporary_directory) / ".staging"
            staging_directory.mkdir()
            output = staging_directory / "video-1-Game.mp4"
            output.write_bytes(b"video")
            options_seen = {}

            class FakeYoutubeDL:
                def __init__(self, options):
                    options_seen.update(options)

                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return False

                def download(self, _urls):
                    for hook in options_seen["progress_hooks"]:
                        hook(
                            {
                                "status": "downloading",
                                "downloaded_bytes": 1,
                                "total_bytes": 10,
                                "eta": 10927,
                            }
                        )
                    for hook in options_seen["post_hooks"]:
                        hook(str(output))
                    return 0

            class FakeDownloadError(Exception):
                pass

            fake_yt_dlp = SimpleNamespace(
                YoutubeDL=FakeYoutubeDL,
                utils=SimpleNamespace(DownloadError=FakeDownloadError),
            )
            reported_paths = []
            events = []
            resume_event = threading.Event()
            resume_event.set()

            def record_progress(_logger, message, complete=False):
                events.append(("progress", message, complete))

            class CaptureHandler(logging.Handler):
                def emit(self, record):
                    events.append(("log", record.getMessage()))

            logger = logging.Logger("test-yt-dlp-success", logging.INFO)
            logger.addHandler(CaptureHandler())

            with mock.patch.dict(
                sys.modules, {"yt_dlp": fake_yt_dlp}
            ), mock.patch.object(
                download_watcher,
                "log_download_progress",
                side_effect=record_progress,
            ):
                result = download_watcher.download_archive_video(
                    {"id": "video-1", "title": "Game"},
                    threading.Event(),
                    resume_event,
                    staging_directory,
                    logger,
                    lambda _video_id, path: reported_paths.append(path),
                    output_title="Games",
                )

            self.assertEqual(result, [output])
            self.assertEqual(reported_paths, [output])
            progress_event = next(event for event in events if event[0] == "progress")
            self.assertIn("ETA 03:02:07", progress_event[1])
            self.assertEqual(
                events[-2:],
                [
                    ("progress", "VOD video-1 download complete.", True),
                    ("log", "Finished downloading Twitch VOD video-1."),
                ],
            )
            self.assertEqual(options_seen["paths"]["home"], str(staging_directory))
            self.assertEqual(options_seen["outtmpl"], "%(id)s-Games.%(ext)s")
            self.assertEqual(
                options_seen["outtmpl"] % {"id": "v1", "ext": "mp4"},
                "v1-Games.mp4",
            )
            self.assertEqual(
                options_seen["paths"]["temp"], str(staging_directory / ".tmp")
            )
            self.assertEqual(options_seen["fixup"], "detect_or_warn")

    def test_failed_file_move_is_retried_after_restart(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            output_root = root / "output"
            staging_directory = (
                root
                / "twitch_live_organizer"
                / download_watcher.DOWNLOAD_STAGING_DIRECTORY_NAME
            )
            staging_directory.mkdir(parents=True)
            source = staging_directory / "video-1-Game.mp4"
            source.write_bytes(b"video")
            legacy_folder = root / "old-watch-folder"
            legacy_folder.mkdir()
            unrelated = legacy_folder / "manual.mp4"
            unrelated.write_bytes(b"unrelated")
            state_path = root / "archive-state.json"
            activity_lock = threading.Lock()
            move_lock_states = []
            save_archive_state(
                state_path,
                "video-1",
                [PendingDownload("video-1", source)],
            )
            logger = logging.getLogger("test-download-watcher")
            logger.addHandler(logging.NullHandler())

            class FailingOrganizer:
                def __init__(self, *_args):
                    pass

                def process_file(self, _path):
                    move_lock_states.append(activity_lock.locked())
                    first_stop.set()
                    raise OSError("temporary move failure")

            class StopAfterProcessing(FileOrganizer):
                def process_file(self, path):
                    move_lock_states.append(activity_lock.locked())
                    result = super().process_file(path)
                    second_stop.set()
                    return result

            def run_watcher(stop_event, organizer_class):
                resume_event = threading.Event()
                resume_event.set()
                with mock.patch.object(
                    download_watcher, "TwitchClient", TwitchStub
                ), mock.patch.object(
                    download_watcher, "FileOrganizer", organizer_class
                ):
                    download_watcher.watch(
                        stop_event,
                        resume_event,
                        activity_lock=activity_lock,
                        client_id="client",
                        client_secret="secret",
                        channel_login="channel",
                        download_directory=staging_directory,
                        output_root=output_root,
                        category_to_directory={"Game": "Games"},
                        archive_state_path=state_path,
                        logger=logger,
                    )

            first_stop = threading.Event()
            run_watcher(first_stop, FailingOrganizer)
            self.assertTrue(source.exists())
            self.assertEqual(move_lock_states, [True])
            self.assertEqual(
                load_archive_state(state_path)[2],
                [PendingDownload("video-1", source)],
            )

            second_stop = threading.Event()
            run_watcher(second_stop, StopAfterProcessing)

            self.assertFalse(source.exists())
            self.assertTrue(unrelated.exists())
            self.assertTrue((output_root / "Games" / "Games #1.mp4").exists())
            self.assertEqual(load_archive_state(state_path)[2], [])
            self.assertEqual(move_lock_states, [True, True])


if __name__ == "__main__":
    unittest.main()
