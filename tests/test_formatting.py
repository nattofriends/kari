import unittest
from unittest.mock import MagicMock

import kari


class TestFormatting(unittest.TestCase):
    def test_delink_channel_with_label(self):
        self.assertEqual(kari.reformat_slack('<#C01234567|general>'), '#general')

    def test_delink_channel_bare(self):
        self.assertEqual(kari.reformat_slack('<#C01234567>'), '#C01234567')

    def test_delink_url_with_label(self):
        self.assertEqual(kari.reformat_slack('<https://example.com|Example Site>'), 'https://example.com')

    def test_delink_url_bare(self):
        self.assertEqual(kari.reformat_slack('<https://example.com>'), 'https://example.com')

    def test_reformat_slack_markdown(self):
        self.assertEqual(kari.reformat_slack('*bold*'), '\x02bold\x02')
        self.assertEqual(kari.reformat_slack('_italic_'), '\x1ditalic\x1d')
        self.assertEqual(
            kari.reformat_slack('*bold* and _italic_'),
            '\x02bold\x02 and \x1ditalic\x1d',
        )

    def test_reformat_slack_html_and_emoji(self):
        result = kari.reformat_slack('&lt;test &amp; code&gt; :smile:')
        self.assertIn('<test & code>', result)
        self.assertIn('😄', result)

    def test_reformat_irc_formatting(self):
        self.assertEqual(kari.reformat_irc('hello \x02bold\x02 world'), 'hello *bold* world')
        self.assertEqual(kari.reformat_irc('hello \x1ditalic\x1d world'), 'hello _italic_ world')
        self.assertEqual(kari.reformat_irc('hello \x1funder\x1f world'), 'hello _under_ world')

    def test_reformat_irc_word_boundary_zero_width_space(self):
        # Slack markdown formatting requires whitespace or boundaries.
        # Boundary touching alphanumeric chars should have \u200b inserted.
        self.assertEqual(kari.reformat_irc('\x02bold\x02word'), '*bold*\u200bword')
        self.assertEqual(kari.reformat_irc('word\x02bold\x02'), 'word\u200b*bold*')

    def test_reformat_irc_unclosed_span(self):
        # Control code without a closing code should close at string end
        self.assertEqual(kari.reformat_irc('\x02bold'), '*bold*')

    def test_get_quoting_format(self):
        self.assertEqual(kari.get_quoting_format(None), '<{nick}> {message}')
        self.assertEqual(kari.get_quoting_format('bot_message'), '<{nick}> {message}')
        self.assertEqual(kari.get_quoting_format('thread_broadcast'), '<{nick}> {message}')
        self.assertEqual(kari.get_quoting_format('me_message'), '* {nick} {message}')
        self.assertIsNone(kari.get_quoting_format('unknown_type'))

    def test_extract_pm_config(self):
        kari_instance = object.__new__(kari.Kari)

        valid = kari_instance._extract_pm_config('libera/alice')
        self.assertEqual(valid, {'server': 'libera', 'target': 'alice'})

        # Verifies case normalization and whitespace stripping
        normalized = kari_instance._extract_pm_config('  libera/Alice_Smith  ')
        self.assertEqual(normalized, {'server': 'libera', 'target': 'alice_smith'})

        self.assertIsNone(kari_instance._extract_pm_config('general discussion'))
        self.assertIsNone(kari_instance._extract_pm_config('too/many/slashes'))
        self.assertIsNone(kari_instance._extract_pm_config(''))

    def test_privmsg_disconnected_or_none(self):
        # When connection is None, privmsg should safely drop the message without raising
        kari.privmsg(None, '#channel', 'hello')

        # When connection reports not connected, should safely drop
        mock_conn = MagicMock()
        mock_conn.is_connected.return_value = False
        kari.privmsg(mock_conn, '#channel', 'hello')
        mock_conn.privmsg.assert_not_called()

    def test_privmsg_socket_error_handled(self):
        mock_conn = MagicMock()
        mock_conn.is_connected.return_value = True
        mock_conn.transmit_encoding = 'utf-8'
        mock_conn.privmsg.side_effect = OSError('Socket broken')

        # Should log and return without raising
        kari.privmsg(mock_conn, '#channel', 'hello')

    def test_privmsg_multiline_split(self):
        mock_conn = MagicMock()
        mock_conn.transmit_encoding = 'utf-8'

        kari.privmsg(mock_conn, '#channel', 'line 1\nline 2\nline 3', should_reformat=False)

        self.assertEqual(mock_conn.privmsg.call_count, 3)
        mock_conn.privmsg.assert_any_call('#channel', 'line 1')
        mock_conn.privmsg.assert_any_call('#channel', 'line 2')
        mock_conn.privmsg.assert_any_call('#channel', 'line 3')

    def test_privmsg_respects_512_byte_limit_and_word_wraps(self):
        mock_conn = MagicMock()
        mock_conn.transmit_encoding = 'utf-8'

        channel = '#test-channel'
        # Long message that exceeds limit
        long_message = 'quick brown fox ' * 40
        kari.privmsg(mock_conn, channel, long_message, should_reformat=False)

        self.assertGreater(mock_conn.privmsg.call_count, 1)

        for call in mock_conn.privmsg.call_args_list:
            target, chunk = call[0]
            self.assertEqual(target, channel)
            # Reconstruct raw IRC command and verify it's <= 512 bytes
            raw = f'PRIVMSG {channel} :{chunk}\r\n'.encode('utf-8')
            self.assertLessEqual(len(raw), 512)

    def test_privmsg_multibyte_utf8_safety(self):
        mock_conn = MagicMock()
        mock_conn.transmit_encoding = 'utf-8'

        channel = '#test'
        # 4-byte UTF-8 emojis repeated
        emoji_message = '🎉' * 150
        kari.privmsg(mock_conn, channel, emoji_message, should_reformat=False)

        for call in mock_conn.privmsg.call_args_list:
            target, chunk = call[0]
            raw = f'PRIVMSG {channel} :{chunk}\r\n'.encode('utf-8')
            self.assertLessEqual(len(raw), 512)
            # Chunk must be valid utf-8 text
            self.assertEqual(chunk.encode('utf-8').decode('utf-8'), chunk)


    def test_get_slack_channel_cached_and_fallback(self):
        instance = object.__new__(kari.Kari)
        instance.slack_channels = kari.KeyViewList([{'id': 'C1', 'name': 'general'}])
        instance.slack_channel_by_id = instance.slack_channels.register_itemgetter('id')
        instance.slack_api = MagicMock()

        # 1. Cached lookup: should not call API
        ch1 = instance.get_slack_channel('C1')
        self.assertEqual(ch1, {'id': 'C1', 'name': 'general'})
        instance.slack_api.assert_not_called()

        # 2. Missing channel: falls back to conversations.info API
        instance.slack_api.return_value = {'ok': True, 'channel': {'id': 'C2', 'name': 'random'}}
        ch2 = instance.get_slack_channel('C2')
        self.assertEqual(ch2, {'id': 'C2', 'name': 'random'})
        instance.slack_api.assert_called_once_with('conversations.info', {'channel': 'C2'})

        # 3. Subsequent lookup: now cached in slack_channels and slack_channel_by_id
        instance.slack_api.reset_mock()
        ch2_cached = instance.get_slack_channel('C2')
        self.assertEqual(ch2_cached, {'id': 'C2', 'name': 'random'})
        instance.slack_api.assert_not_called()

    def test_get_slack_user_cached_and_fallback(self):
        instance = object.__new__(kari.Kari)
        instance.slack_users = kari.KeyViewList([{'id': 'U1', 'name': 'alice'}])
        instance.slack_user_by_id = instance.slack_users.register_itemgetter('id')
        instance.slack_api = MagicMock()

        # 1. Cached lookup
        u1 = instance.get_slack_user('U1')
        self.assertEqual(u1, {'id': 'U1', 'name': 'alice'})
        instance.slack_api.assert_not_called()

        # 2. Missing user: falls back to users.info API
        instance.slack_api.return_value = {'ok': True, 'user': {'id': 'U2', 'name': 'bob'}}
        u2 = instance.get_slack_user('U2')
        self.assertEqual(u2, {'id': 'U2', 'name': 'bob'})
        instance.slack_api.assert_called_once_with('users.info', {'user': 'U2'})

        # 3. Subsequent lookup cached
        instance.slack_api.reset_mock()
        u2_cached = instance.get_slack_user('U2')
        self.assertEqual(u2_cached, {'id': 'U2', 'name': 'bob'})
        instance.slack_api.assert_not_called()


if __name__ == '__main__':
    unittest.main()
