import unittest
import vlc_import as m


class ImporterSmokeTests(unittest.TestCase):
    def test_release_version(self):
        self.assertEqual(m.VERSION, '2.2.1-rc7-dev1')

    def test_playlist_url(self):
        self.assertEqual(m.canonical_url('https://music.youtube.com/playlist?list=PLsynthetic'),
                         ('https://www.youtube.com/playlist?list=PLsynthetic', 'PLsynthetic'))

    def test_reject_foreign_host(self):
        with self.assertRaises(ValueError):
            m.canonical_url('https://example.invalid/playlist?list=PLsynthetic')

    def test_reject_single_video(self):
        with self.assertRaises(ValueError):
            m.canonical_url('https://www.youtube.com/watch?v=synthetic')

    def test_presentation_suffix(self):
        self.assertEqual(m.track_title('Example Artist - Example Song (Official Audio)', 'Example Artist'), 'Example Song')

    def test_remix_suffix_preserved(self):
        self.assertEqual(m.track_title('Example Song (Remix)'), 'Example Song (Remix)')

    def test_changed_playlist_rejected(self):
        with self.assertRaises(m.PlaylistChanged):
            m.guard_playlist_snapshot([{'id': 'a'}, {'id': 'b'}], [{'id': 'b'}, {'id': 'a'}])

    def test_unchanged_playlist(self):
        m.guard_playlist_snapshot([{'id': 'a'}], [{'id': 'a', 'title': 'Updated description'}])
