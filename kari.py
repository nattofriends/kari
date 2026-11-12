import functools
import html
import json
import logging
import re
import socket
import ssl
import string
import threading
import time
import asyncio
from asyncio import get_event_loop
from collections import defaultdict
from itertools import zip_longest
from hashlib import md5
from io import BytesIO
from os.path import basename

import attr
import requests
import websockets
import irc.client
import yaml
import emoji
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from key_view import KeyViewList


LETTERS_NUMBERS = string.ascii_letters + string.digits

REQUEST_TIMEOUT = 10
UPLOAD_REQUEST_TIMEOUT = 60


log = logging.getLogger('kari')


class Disconnection(Exception):
    pass


NETWORK_ERRORS = (
    socket.error,
    OSError,
    ssl.SSLError,
    irc.client.ServerConnectionError,
    Disconnection,
    ConnectionError,
)


@attr.s
class IRCServer:
    conf = attr.ib()
    conn = attr.ib()

    @property
    def name(self):
        return self.conf['name']


@attr.s
class IRCChannel:
    name = attr.ib()
    server = attr.ib()

    @classmethod
    def get_full_name(cls, server_name, channel_name):
        return f'{server_name}:{channel_name}'

    @property
    def full_name(self):
        return self.get_full_name(self.server.conf['name'], self.name)


@attr.s
class Bridge:
    slack_channel = attr.ib()
    irc_channel = attr.ib()


class Kari:
    def __init__(self):
        with open('config.yaml') as fh:
            config = yaml.safe_load(fh)

        self.mirror_conf = config['slack']['file_mirror']

        # Set up Slack session first so all API calls benefit from retry adapter.
        self.slack_session = requests.Session()
        self.slack_session.request = functools.partial(self.slack_session.request, timeout=REQUEST_TIMEOUT)
        adapter = HTTPAdapter(max_retries=Retry(
            total=3,
            backoff_factor=0.1,
        ))
        self.slack_session.mount('http://', adapter)
        self.slack_session.mount('https://', adapter)

        self.slack_session.headers.update({
            'Authorization': f"Bearer {config['slack']['token']}"
        })
        self.slack_socket_token_header = {
            'Authorization': f"Bearer {config['slack']['websocket_token']}"
        }

        # Fetch avatar map using a separate token via the configured session.
        avatar_resp = self.slack_session.post(
            'https://slack.com/api/users.list',
            data=None,
            headers={'Authorization': f"Bearer {config['slack']['avatar_pilfering_token']}"},
        ).json()
        self.irc_username_to_slack_avatar = {u['name']: u['profile']['image_512'] for u in avatar_resp.get('members', [])}

        self.slack_channels = KeyViewList(self._slack_paginated_api('conversations.list', 'channels'))
        self.slack_users = KeyViewList(self._slack_paginated_api('users.list', 'members'))

        self.slack_channel_by_name = self.slack_channels.register_itemgetter('name')
        self.slack_channel_by_id = self.slack_channels.register_itemgetter('id')

        own_user = next((u for u in self.slack_users if u['name'] == config['slack']['username']), None)
        if not own_user:
            raise ValueError(f"Configured bot username '{config['slack']['username']}' not found in Slack workspace")
        self.slack_own_user_id = own_user['id']

        real_user = next((u for u in self.slack_users if u['name'] == config['slack']['realuser_username']), None)
        if not real_user:
            raise ValueError(f"Configured realuser username '{config['slack']['realuser_username']}' not found in Slack workspace")
        self.slack_real_user_id = real_user['id']
        self.slack_user_by_id = self.slack_users.register_itemgetter('id')

        self._init_error_channel(config['slack']['errors'][1:])

        self.slack_ws = None

        self.bridges = KeyViewList()
        self.bridge_by_irc_full_name = self.bridges.register_attrgetter('irc_channel.full_name')
        self.bridge_by_slack_channel = self.bridges.register_attrgetter('slack_channel')

        self.irc_servers = KeyViewList()
        self.irc_server_by_conn = self.irc_servers.register_attrgetter('conn')
        self.irc_server_by_name = self.irc_servers.register_attrgetter('name')

        # Topic data is used for establishing PM linkage as they aren't explicitly mapped
        irc_server_to_pm_channels = defaultdict(list)
        for channel in self.slack_channels:
            if 'topic' in channel:
                pm_config = self._extract_pm_config(channel['topic']['value'])
                if pm_config:
                    log.info(f'Found PM configuration for {channel["name"]}: {pm_config}')
                    irc_server_to_pm_channels[
                        pm_config['server']
                    ].append(
                        (pm_config['target'], '#' + channel['name']),
                    )

        for irc_conf in config['irc']:
            irc_server = IRCServer(conf=irc_conf, conn=None)
            self.irc_servers.append(irc_server)

            for irc_channel_name, slack_channel_name in irc_conf['channels'].items():
                slack_channel = self.slack_channel_by_name[slack_channel_name[1:]]
                if not slack_channel['is_member']:
                    self._slack_join(slack_channel['id'])
                irc_channel = IRCChannel(name=irc_channel_name, server=irc_server)
                bridge = Bridge(slack_channel=slack_channel_name, irc_channel=irc_channel)
                log.debug(f'Setting up bridge: {bridge}')

                self.bridges.append(bridge)

            for irc_target_user_name, slack_channel_name in irc_server_to_pm_channels[irc_conf['name']]:
                slack_channel = self.slack_channel_by_name[slack_channel_name[1:]]
                if not slack_channel['is_member']:
                    self._slack_join(slack_channel['id'])
                irc_channel = IRCChannel(name=irc_target_user_name, server=irc_server)
                bridge = Bridge(slack_channel=slack_channel_name, irc_channel=irc_channel)
                log.debug(f'Setting up bridge: {bridge}')

                self.bridges.append(bridge)

        # Set up IRC
        irc_thread = threading.Thread(
            target=self.irc_connect,
            args=(config,),
            daemon=True,
        )
        irc_thread.start()

        self.loop = get_event_loop()

        # Cede control to asyncio -> slack.
        self.loop.run_until_complete(self.slack_connect())

    def _init_error_channel(self, error_channel_name):
        error_channel = self.slack_channel_by_name.get(error_channel_name)

        if not error_channel:
            raise ValueError(f'Configured error channel #{error_channel_name} does not exist')

        if not error_channel['is_member']:
            raise ValueError(f"Bot not joined to configured slack channel #{error_channel_name}")
        self.slack_error_channel_id = error_channel['id']



    def slack_api(self, endpoint, params=None, headers=None):
        before = time.time()
        resp = self.slack_session.post(
            f'https://slack.com/api/{endpoint}',
            data=params,
            headers=headers,
        )
        duration = time.time() - before
        log.info(f"API request took {duration}s")
        resp.raise_for_status()
        resp = resp.json()

        if not resp['ok']:
            log.error('Error received from Slack API: %s', resp)
            if endpoint != 'chat.postMessage':
                # Hopefully no loops are created.
                self.slack_error(f'Error from Slack API ({endpoint}): ```{resp}```')

        return resp

    def _slack_paginated_api(self, endpoint, items_key, params=None):
        items = []
        params = dict(params or {})
        while True:
            resp = self.slack_api(endpoint, params=params)
            if not resp.get('ok'):
                raise RuntimeError(f"Slack API call '{endpoint}' failed: {resp}")
            items.extend(resp.get(items_key, []))
            cursor = resp.get('response_metadata', {}).get('next_cursor')
            if not cursor:
                break
            params['cursor'] = cursor
        return items

    def get_slack_channel(self, channel_id):
        channel = self.slack_channel_by_id.get(channel_id)
        if not channel:
            try:
                resp = self.slack_api('conversations.info', {'channel': channel_id})
                if resp.get('ok'):
                    channel = resp['channel']
                    if channel not in self.slack_channels:
                        self.slack_channels.append(channel)
            except Exception as ex:
                log.warning(f'Failed to fetch channel {channel_id} from Slack API: {ex}')
        return channel

    def get_slack_user(self, user_id):
        user = self.slack_user_by_id.get(user_id)
        if not user:
            try:
                resp = self.slack_api('users.info', {'user': user_id})
                if resp.get('ok'):
                    user = resp['user']
                    if user not in self.slack_users:
                        self.slack_users.append(user)
            except Exception as ex:
                log.warning(f'Failed to fetch user {user_id} from Slack API: {ex}')
        return user

    def irc_connect(self, config):
        while True:
            reactor = irc.client.Reactor()

            try:
                for irc_server in self.irc_servers:
                    if irc_server.conf.get('ssl', False):
                        ssl_ctx = ssl.create_default_context()
                        ssl_ctx.check_hostname = irc_server.conf.get('verify_ssl', True)
                        if not ssl_ctx.check_hostname:
                            ssl_ctx.verify_mode = ssl.CERT_NONE
                        wrapper = functools.partial(ssl_ctx.wrap_socket, server_hostname=irc_server.conf['hostname'])
                    else:
                        def wrapper(x): return x

                    irc_server.conn = reactor.server().connect(
                        server=irc_server.conf['hostname'],
                        port=int(irc_server.conf['port']),
                        nickname=irc_server.conf['nickname'],
                        password=irc_server.conf.get('password'),
                        connect_factory=irc.connection.Factory(wrapper=wrapper),
                    )

                self.irc_servers.refresh()

                reactor.add_global_handler('pubmsg', self.irc_message)
                reactor.add_global_handler('privmsg', self.irc_message)
                reactor.add_global_handler('action', self.irc_message)
                reactor.add_global_handler('disconnect', self.irc_disconnect)

                reactor.process_forever(timeout=60.0)
            except NETWORK_ERRORS as ex:
                log.error(f'Received network exception from IRC: {ex}, retrying in 5s...')
                time.sleep(5)
            finally:
                for sock in list(getattr(reactor, 'sockets', [])):
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                        sock.close()
                    except Exception:
                        pass

    async def slack_connect(self):
        while True:
            try:
                resp = self.slack_api(
                    'apps.connections.open',
                    headers=self.slack_socket_token_header,
                )
            except Exception as ex:
                log.error(f'Exception calling apps.connections.open: {ex}, retrying in 5s')
                await asyncio.sleep(5)
                continue

            try:
                async with websockets.connect(resp['url']) as ws:
                    self.slack_ws = ws
                    while True:
                        msg = await ws.recv()
                        msg = json.loads(msg)
                        await self.slack_event(msg)
            except Disconnection:
                log.error('Slack remote wants to disconnect gracefully, reconnecting')
            except websockets.exceptions.ConnectionClosed as ex:
                log.error(f'Exception from websockets: {ex}, reconnecting in 5s')
            except Exception as ex:
                log.error(f'Exception from Slack websocket: {ex}, reconnecting in 5s')
            finally:
                self.slack_ws = None

            await asyncio.sleep(5)

    def _extract_pm_config(self, topic):
        m = re.fullmatch(r'(?P<server>[^/]+)/(?P<target>[^/]+)', topic.strip())
        if m:
            res = m.groupdict()
            res['target'] = res['target'].lower()
            return res
        return None

    def _slack_join(self, channel_id):
        self.slack_api('conversations.join', {'channel': channel_id})

    def _slack_invite(self, channel_id):
        self.slack_api(
            'conversations.invite',
            {
                'channel': channel_id,
                'users': self.slack_real_user_id,
            },
        )

    def irc_disconnect(self, conn, event):
        # Throw control back to irc_connect
        log.debug('Got disconnect event, raising exception')
        raise Disconnection()

    def irc_message(self, conn, event):
        if not self.slack_ws:
            log.debug('Ignoring IRC message because Slack is not yet connected')
            return

        irc_server = self.irc_server_by_conn[conn]

        # Contextual text transformations
        text = event.arguments[0]
        if event.type == 'action':
            text = '_' + text + '_'
        nick = event.source.nick
        if event.source.nick in irc_server.conf.get('deprefix', []):
            m = re.match(r'<([^>]+)> (.*)', text)
            if m:
                nick = m[1]
                text = m[2]

        if event.source.nick.startswith('*'):
            self.slack_error("Message from internal {}: {}".format(
                event.source.nick,
                reformat_irc(text),
            ))
            return

        is_public = event.target.startswith('#')

        slack_channel_name = None
        peer = None
        if is_public:
            peer = event.target
        else:
            peer = event.source.nick.lower()

        full_name = IRCChannel.get_full_name(
            irc_server.conf['name'],
            peer,
        )
        log.debug(f'Looking for bridge for {full_name}')
        bridge = self.bridge_by_irc_full_name.get(full_name)

        if bridge:
            log.debug(f'Found bridge {bridge}')
            slack_channel_name = bridge.slack_channel[1:]
        elif not is_public:
            # Time to create channel!
            slack_channel_name = f'dm-{event.source.nick.lower()[:18]}'

            if self.slack_channel_by_name.get(slack_channel_name):
                log.error('Tried to create a DM channel for %s, but %s already exists and is configured for something else', event.source.nick, slack_channel_name)
                self.slack_error(f'Tried to create a DM channel for {event.source.nick}, but {slack_channel_name} already exists and is configured for something else')
                return

            log.debug(f'Creating DM channel {slack_channel_name}')

            resp = self.slack_api(
                'conversations.create',
                {
                    'name': slack_channel_name,
                    'validate': True,
                },
            )
            if not resp['ok']:
                return

            channel = resp['channel']
            self.slack_channels.append(channel)

            resp = self.slack_api(
                'conversations.setTopic',
                {
                    'channel': channel['id'],
                    'topic': f'{irc_server.conf["name"]}/{event.source.nick.lower()}'
                },
            )
            if not resp['ok']:
                return

            # Register bridge immediately to prevent race with subsequent IRC messages
            irc_channel = IRCChannel(name=event.source.nick.lower(), server=irc_server)
            bridge = Bridge(slack_channel='#' + slack_channel_name, irc_channel=irc_channel)
            log.debug(f'Registering DM bridge: {bridge}')
            self.bridges.append(bridge)

            # Invite after configuring otherwise we will complain about getting a join message from the real user for a channel not yet configured.
            self._slack_invite(channel['id'])

        if not slack_channel_name:
            log.error('%s not configured for slack, ignoring', event.target)
            return

        # Can't impersonate user from RTM API, have to use postMessage.
        self.slack_api(
            "chat.postMessage",
            {
                'username': nick,
                'text': reformat_irc(text),
                'channel': self.slack_channel_by_name[slack_channel_name]['id'],
                'icon_url': self.irc_username_to_slack_avatar.get(
                    irc_server.conf.get('users', {}).get(
                        nick
                    ) or nick.lower(),
                    f'https://api.dicebear.com/7.x/personas/png?seed={md5(nick.lower().encode("utf-8")).hexdigest()}',
                ),
                'unfurl_links': True,
                'unfurl_media': True,
                'parse': 'full',
            }
        )

    def slack_error(self, error_msg):
        if not hasattr(self, 'slack_error_channel_id'):
            log.error(f'Slack error before error channel initialized: {error_msg}')
            return
        self.slack_api(
            "chat.postMessage",
            {
                'text': error_msg,
                'channel': self.slack_error_channel_id,
            }
        )

    def mirror_upload(self, slack_channel, slack_ts, irc_conn, irc_channel, slack_url):
        log.info(f'Mirroring {slack_url}')
        max_size = 50 * 1024 * 1024  # 50MB limit

        try:
            with self.slack_session.get(slack_url, stream=True) as r:
                r.raise_for_status()
                content_length = r.headers.get('Content-Length')
                if content_length and int(content_length) > max_size:
                    log.warning(f'File {slack_url} exceeds size limit ({content_length} bytes), skipping mirror')
                    return

                buf = BytesIO()
                downloaded = 0
                for chunk in r.iter_content(chunk_size=65536):
                    downloaded += len(chunk)
                    if downloaded > max_size:
                        log.warning(f'File {slack_url} exceeded 50MB stream limit, skipping mirror')
                        return
                    buf.write(chunk)

                content_type = r.headers.get('Content-Type', 'application/octet-stream')

            upload_resp = requests.post(
                self.mirror_conf['host'],
                data={'k': self.mirror_conf['key']},
                files={'f': (basename(slack_url), buf.getvalue(), content_type)},
                timeout=UPLOAD_REQUEST_TIMEOUT,
            ).json()

            self.slack_api(
                "chat.postMessage",
                {
                    'username': 'pshuu_mirror',
                    'text': upload_resp['share_url'],
                    'channel': slack_channel,
                    'thread_ts': slack_ts,
                    'reply_broadcast': True,
                    'unfurl_links': False,
                    'unfurl_media': False,
                }
            )
        except Exception as ex:
            log.error(f'Failed to mirror upload {slack_url}: {ex}')

    async def slack_event(self, msg):
        if 'envelope_id' in msg:
            await self.slack_ws.send(json.dumps({'envelope_id': msg['envelope_id']}))

        type_ = msg.get('type')

        try:
            if type_ == 'events_api' and msg['payload'].get('type') == 'event_callback':
                # I love doubly enveloped messages
                self.slack_message(msg['payload']['event'])
            elif type_ == 'hello':
                debug_info = msg['debug_info']
                log.debug(f"Connected to {debug_info['host']}, connection should last {debug_info['approximate_connection_time']}s")
            elif type_ == 'disconnect':
                raise Disconnection()
        except Disconnection:
            raise
        except Exception as ex:
            log.error(f'Error processing slack event: {ex}', exc_info=True)

    def slack_message(self, msg):
        type_ = msg.get('type')
        subtype = msg.get('subtype')

        if type_ == 'message':
            # Error channel?
            if msg['channel'] == self.slack_error_channel_id:
                return

            slack_channel = self.get_slack_channel(msg['channel'])
            if not slack_channel:
                log.error(f"{msg['channel']} not found in Slack channels, ignoring")
                return
            slack_channel_name = f"#{slack_channel['name']}"
            bridge = self.bridge_by_slack_channel.get(slack_channel_name)

            # Slack-only channel?
            # If it's a channel_topic, we could be reconfiguring a PM room
            if not bridge:
                if subtype == 'channel_topic':
                    irc_conn = None
                    irc_channel_name = None
                else:
                    log.error('%s not configured for irc, ignoring', slack_channel_name)
                    self.slack_error(f'{slack_channel_name} not configured for irc, ignoring')
                    return
            else:
                irc_conn = bridge.irc_channel.server.conn
                irc_channel_name = bridge.irc_channel.name

            if subtype in ('message_replied', 'thread_broadcast', 'file_share', None):
                # Normal message

                # TODO: For non-broadcast replies, fetch the other replies from Slack, they aren't sent with this message any more
                # TODO: Only quotepost on the first reply or if a period of time has passed.

                # We want to post any shares before the text we're commenting on them with
                if 'files' in msg:
                    for file in msg['files']:
                        threading.Thread(
                            target=self.mirror_upload,
                            args=(msg['channel'], msg['ts'], irc_conn, irc_channel_name, file['url_private']),
                            daemon=True,
                        ).start()

                # Slack only provides 'root' for a thread broadcast message and
                # provides nothing for message replies, so that sucks.
                # Also, don't quotepost for the specific case of the internal pshuu mirror.
                if 'root' in msg and msg.get('username') != 'pshuu_mirror':
                    root = msg['root']
                    if 'type' in root and root['type'] == 'message':
                        quoting_format = get_quoting_format(root.get('subtype'))
                        # No user if bot
                        if 'user' in root:
                            user = self.get_slack_user(root['user'])
                            nick = user['name'] if user else root['user']
                        else:
                            nick = root['username']

                        text = '\n'.join(
                            quoting_format.format(nick=nick, message=reformat_slack(line))
                            for line in root['text'].split('\n')
                        )

                        privmsg(irc_conn, irc_channel_name, text, should_reformat=False)

                # Now send the actual message
                if 'text' in msg and msg['text'] != '':
                    privmsg(irc_conn, irc_channel_name, msg['text'])

            elif subtype == 'me_message':
                if irc_conn and irc_conn.is_connected():
                    try:
                        irc_conn.action(irc_channel_name, emojize(msg['text']))
                    except Exception as ex:
                        log.error(f'Failed to send IRC action to {irc_channel_name}: {ex}')
                else:
                    log.warning(f'IRC connection not available, dropping action for {irc_channel_name}')
            elif subtype == 'channel_topic':
                log.info('Channel topic changed event: %s', msg)

                # Is this a PM bridge?
                if irc_channel_name and irc_channel_name.startswith('#'):
                    return

                # Register new mapping if any
                pm_config = self._extract_pm_config(msg['topic'])
                if pm_config:
                    irc_server = self.irc_server_by_name.get(pm_config['server'])

                    if not irc_server:
                        log.error('Nonexistent server specified in Slack channel topic: %s to configure %s', pm_config['server'], slack_channel_name)
                        return

                    # If already bridged to this exact target, nothing to update
                    if bridge and bridge.irc_channel.name == pm_config['target'] and bridge.irc_channel.server == irc_server:
                        return

                    # Deregister old mapping if there is any
                    if bridge:
                        log.info('Removing mapping between Slack %s and IRC %s', slack_channel_name, irc_channel_name)
                        self.bridges.remove(bridge)

                    log.info('Adding mapping between Slack %s and IRC %s', slack_channel_name, pm_config['target'])
                    irc_channel = IRCChannel(name=pm_config['target'], server=irc_server)
                    bridge = Bridge(slack_channel=slack_channel_name, irc_channel=irc_channel)

                    self.bridges.append(bridge)
            elif subtype in ('bot_message',):
                pass
            else:
                log.debug(f'Not handling message event subtype {subtype}')
        elif type_ == 'channel_joined':
            log.info('Channel joined event: %s', msg)
            channel = msg['channel']
            if channel['id'] not in self.slack_channel_by_id:
                self.slack_channels.append(channel)

            slack_channel_name = f"#{channel['name']}"

            # Register new mapping if any
            pm_config = self._extract_pm_config(channel['topic']['value'])
            if pm_config:
                irc_server = self.irc_server_by_name.get(pm_config['server'])

                if not irc_server:
                    log.error('Nonexistent server specified in Slack channel topic: %s to configure %s', pm_config['server'], slack_channel_name)
                    return

                log.info('Adding mapping between Slack %s and IRC %s', slack_channel_name, pm_config['target'])
                irc_channel = IRCChannel(name=pm_config['target'], server=irc_server)
                bridge = Bridge(slack_channel=slack_channel_name, irc_channel=irc_channel)

                self.bridges.append(bridge)
        elif type_ == 'channel_created':
            log.info('Channel created event: %s', msg)
            if msg['channel']['id'] not in self.slack_channel_by_id:
                self.slack_channels.append(msg['channel'])
        elif type_ == 'channel_rename':
            log.info('Channel renamed event: %s', msg)

            slack_channel = self.get_slack_channel(msg['channel']['id'])
            if slack_channel:
                slack_channel_name = f"#{slack_channel['name']}"
                bridge = self.bridge_by_slack_channel.get(slack_channel_name)
                if bridge:
                    log.debug(f'Renaming bridge {bridge}')
                    bridge.slack_channel = f"#{msg['channel']['name']}"
                    self.bridge_by_slack_channel.refresh()

                slack_channel['name'] = msg['channel']['name']
                self.slack_channel_by_name.refresh()
        elif type_ == 'channel_deleted':
            log.info('Channel deleted event: %s', msg)

            existing = self.slack_channel_by_id.get(msg['channel'])
            if existing:
                slack_channel_name = f"#{existing['name']}"
                bridge = self.bridge_by_slack_channel.get(slack_channel_name)
                if bridge:
                    log.debug(f'Removing bridge {bridge}')
                    self.bridges.remove(bridge)

                self.slack_channels.remove(existing)
        elif type_ == 'goodbye':
            raise Disconnection()
        elif type_ == 'error':
            log.error('Error from Slack stream: %s', msg)
            self.slack_error(f'Error from Slack stream: ```{msg}```')
        elif type_ in ('hello',):
            pass
        else:
            log.debug(f"Not handling event type {type_}")


def apply_span(msg, span, md_char):
    begin, end = span
    if begin >= len(msg):
        return

    if end is None:
        end = len(msg)
        msg.append('')

    real_begin = begin
    while begin + 1 < len(msg) and msg[begin + 1] == ' ':
        begin += 1

    if begin == 0 or (begin - 1 >= 0 and msg[begin - 1] not in LETTERS_NUMBERS):
        msg[begin] = md_char
    else:
        msg[begin] = '\u200b' + md_char

    if begin != real_begin and real_begin < len(msg):
        msg[real_begin] = ' '

    real_end = end
    while end > 0 and end - 1 < len(msg) and msg[end - 1] == ' ':
        end -= 1

    if end < len(msg):
        if end >= len(msg) - 1 or (end + 1 < len(msg) and msg[end + 1] not in LETTERS_NUMBERS):
            msg[end] = md_char
        else:
            msg[end] = md_char + '\u200b'

    if end != real_end and real_end < len(msg):
        msg[real_end] = ' '


def reformat_irc(msg):
    orig_msg = msg
    msg = list(msg)

    # We could alternatively search for pairs and then deal with
    # any final ones separately
    bold_idxs = (m.start() for m in re.finditer('\x02', orig_msg))
    bold_spans = zip_longest(*[iter(bold_idxs)] * 2)

    for span in bold_spans:
        apply_span(msg, span, '*')

    # Also convert underlines here
    italic_idxs = (m.start() for m in re.finditer('\x1d|\x1f', orig_msg))
    italic_spans = zip_longest(*[iter(italic_idxs)] * 2)

    for span in italic_spans:
        apply_span(msg, span, '_')

    # TODO: strip color formatting

    return ''.join(msg)


def get_quoting_format(inner_subtype):
    quoting_format = None
    if inner_subtype is None or inner_subtype in ('bot_message', 'thread_broadcast'):
        quoting_format = '<{nick}> {message}'
    elif inner_subtype == 'me_message':
        quoting_format = '* {nick} {message}'

    return quoting_format


def delink(match):
    inner = match.group(1)

    # Not handling user references (startswith('@')) because why would you do that
    if inner.startswith('#'):
        if '|' in inner:
            _, name = inner.split('|', 1)
            return '#' + name
        return inner  # bare channel ID with no display name
    else:
        # URL: maybe resolved, maybe not
        if '|' in inner:
            full_url, _ = inner.split('|', 1)
            return full_url
        return inner


def emojize(msg):
    return emoji.emojize(msg, language='alias')


def reformat_slack(msg):
    # Remove linky entities. Users, channels, hyperlinks.
    msg = re.sub(r'<([^>]+)>', delink, msg)
    # Convert Markdown bold and italics to equivalent
    # These have to have come in pairs so it's slightly easier
    # We accept either a leading space, trailing space, or neither, but not both.
    msg = re.sub(r'(?<![a-zA-Z0-9])\*([^ \*][^\*]*|[^\*][^ \*]*)\*(?![a-zA-Z0-9])', '\x02\\1\x02', msg)
    msg = re.sub(r'(?<![a-zA-Z0-9])_([^ _][^_]*|[^_][^ _]*)_(?![a-zA-Z0-9])', '\x1d\\1\x1d', msg)
    # Remove emoji shortcodes and url escapes.
    msg = emojize(html.unescape(msg))
    return msg


def privmsg(irc_conn, irc_channel, msg, should_reformat=True):
    if not irc_conn or not irc_conn.is_connected():
        log.warning(f'IRC connection not available, dropping message for {irc_channel}')
        return

    if should_reformat:
        msg = reformat_slack(msg)

    encoding = getattr(irc_conn, 'transmit_encoding', 'utf-8')
    limit = 512 - len(f'PRIVMSG {irc_channel} :\r\n'.encode(encoding))

    for line in msg.split('\n'):
        while line:
            chunk = line[:limit]
            while len(chunk.encode(encoding)) > limit:
                chunk = chunk[:-1]
            space = chunk.rfind(' ')
            if len(line) > len(chunk) and space > 0:
                chunk = chunk[:space]
            try:
                irc_conn.privmsg(irc_channel, chunk)
            except Exception as ex:
                log.error(f'Failed to send PRIVMSG to {irc_channel}: {ex}')
                return
            line = line[len(chunk):].lstrip(' ')


if __name__ == '__main__':
    # irc...
    logging.addLevelName(8, 'DEBUG')
    logging.basicConfig(
        format='[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s',
        level=0,
    )
    Kari()
