import unittest
from unittest import mock

from twitch_live_organizer.organizer_core.twitch_api import TwitchClient


class TwitchClientTests(unittest.TestCase):
    def test_archived_videos_treats_null_data_as_empty(self):
        twitch = TwitchClient("client-id", "client-secret")
        with mock.patch.object(
            twitch,
            "_get_json",
            return_value={"data": None, "pagination": {}},
        ):
            self.assertEqual(twitch.archived_videos("channel-id"), [])


if __name__ == "__main__":
    unittest.main()
