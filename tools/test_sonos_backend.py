#!/usr/bin/env python3
"""Offline tests for the Sonos backend (sonos_backend.py, sonos_content.py, sonos_upnp.py):
virtual players on loopback backed by fake Sonos players (fake_sonos.py), real HTTP, SOAP and
GENA both ways."""
import html
import http.client
import json
import re
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_sonos
import sonos_backend
import sonos_upnp
import zoneplayers
from content import RADIO_PREFIX
from fake_sonos import entry
from sonos_upnp import DIDL_OPEN
from test_ha_backend import AVT, field, wait_for
from test_zoneplayers import HOUSEHOLD, groups, soap, zp
from backends import ArtStore
from backends import BackendError
from provider_playback import QueueItem

KITCHEN, PATIO = 'RINCON_000E58AAAAAA01400', 'RINCON_000E58BBBBBB01400'
RC = '/MediaRenderer/RenderingControl/Control'
CD = '/MediaServer/ContentDirectory/Control'
STATION_MD = DIDL_OPEN + entry('R:0/0/1', 'Jazz FM', 'R:0/0', 'object.item.audioItem.audioBroadcast') + '</DIDL-Lite>'


def browse(player, object_id, flag='BrowseDirectChildren', start=0, count=500):
    status, body = soap(player, CD, 'ContentDirectory', 'Browse',
                        f'<ObjectID>{object_id}</ObjectID><BrowseFlag>{flag}</BrowseFlag><Filter>*</Filter>'
                        f'<StartingIndex>{start}</StartingIndex><RequestedCount>{count}</RequestedCount><SortCriteria></SortCriteria>')
    return status, body


def calls(player, action):
    return [args for name, args in list(player.calls) if name == action]


class SonosHousehold(unittest.TestCase):
    def setUp(self):
        self.fake = fake_sonos.FakeHousehold()
        self.kitchen = self.fake.add(KITCHEN, 'Kitchen')
        self.patio = self.fake.add(PATIO, 'Patio', volume=35)
        self.fake.library['FV:2'] = [entry('FV:2/1', 'Jazz FM', 'FV:2', 'object.itemobject.item.sonos-favorite',
                                           res='x-sonosapi-stream:s123?sid=254', res_md=STATION_MD, art='/getaa?s=1&u=jazz')]
        self.fake.library['A:ALBUM'] = [entry('A:ALBUM/Album%d' % n, 'Album %d' % n, 'A:ALBUM',
                                              'object.container.album.musicAlbum', container=True,
                                              res='x-rincon-playlist:%s#A:ALBUM/Album%d' % (KITCHEN, n))
                                        for n in range(150)]
        self.logs = []
        self.backend = sonos_backend.SonosBackend([self.kitchen.base], self.logs.append)
        self.backend.start()
        self.assertTrue(self.backend.ready.wait(5), self.logs)
        self.house = zoneplayers.Household(zp, HOUSEHOLD, ['Kitchen', 'Patio', 'Spare'], ['127.0.0.1'] * 3,
                                           self.logs.append, port=0, backends=[self.backend],
                                           refs=[('sonos', KITCHEN), ('sonos', PATIO), None])
        self.house.start('127.0.0.1', ssdp=False)
        self.vkitchen, self.vpatio, self.spare = self.house.players
        self.assertTrue(wait_for(lambda: all(s.healthy and s.read_at for s in self.backend.speakers.values())),
                        self.logs)

    def tearDown(self):
        self.house.close()
        self.backend.close()
        self.fake.close()

    def test_all_sonos_players_unreachable_exposes_bridge_until_a_player_recovers(self):
        house = zoneplayers.Household(zp, HOUSEHOLD, ['Kitchen', 'Patio'], ['127.0.0.1'] * 2,
            lambda _: None, port=0, backends=[self.backend], refs=[('sonos', KITCHEN), ('sonos', PATIO)])
        try:
            self.assertNotIn(['CR100 Bridge'], groups(house.topology()))
            with self.backend.lock:
                for speaker in self.backend.speakers.values(): speaker.available = False
                house.refresh_identities()
                self.assertIn(['CR100 Bridge'], groups(house.topology()))
                self.backend.speakers[KITCHEN].available = True
                house.refresh_identities()
                self.assertNotIn(['CR100 Bridge'], groups(house.topology()))
        finally:
            house.close()

    def ui_status(self, variable, player=None):
        status, body = soap(player or self.vkitchen, '/SystemProperties/Control', 'SystemProperties', 'GetString',
                            '<VariableName>' + variable + '</VariableName>')
        self.assertEqual(status, 200, body)
        return field(body, 'StringValue')

    def test_paused_seek_changes_event_body_without_playing_clock_churn(self):
        state = self.vkitchen.state
        values = state.backend_values()
        values.update(TransportState='PAUSED_PLAYBACK', CurrentTrack='1',
                      CurrentTrackDuration='0:03:05', RelTime='0:00:09')
        with patch.object(state, 'backend_values', return_value=values):
            before = state.last_change()
            values['RelTime'] = '0:00:29'
            changed = state.last_change()
            self.assertNotEqual(before, changed)
            self.assertEqual(ET.fromstring(changed).find('.//{*}RelativeTimePosition').get('val'), '0:00:29')
            for mode, time_value in [('PAUSED_PLAYBACK', 'NOT_IMPLEMENTED'), ('PLAYING', '0:00:09'),
                                      ('STOPPED', '0:00:01')]:
                values.update(TransportState=mode, RelTime=time_value)
                self.assertIsNone(ET.fromstring(state.last_change()).find('.//{*}RelativeTimePosition'))
            values.update(TransportState='PLAYING', RelTime='0:00:09')
            playing = state.last_change()
            values['RelTime'] = '0:00:11'
            self.assertEqual(state.last_change(), playing)

    def test_native_timer_indicator_uses_duration_even_if_generation_stays_positive(self):
        for seconds, generation, wire in (('', '3', '0'), ('0:00:00', '4', '0'),
                                          ('00:00:00', '4', '0'), ('0:15:00', '3', '3'),
                                          ('0:01:00', '0', '1')):
            with self.subTest(seconds=seconds, generation=generation):
                values = dict(RemainingSleepTimerDuration=seconds, CurrentSleepTimerGeneration=generation)
                with patch.object(self.vkitchen.state.backend, 'settings_values', return_value=values):
                    notification = ET.fromstring(self.vkitchen.state.last_change())
                self.assertEqual(notification.find('.//{*}SleepTimerGeneration').get('val'), wire)
                self.assertEqual(values['CurrentSleepTimerGeneration'], generation)

    def test_group_choices_exclude_incompatible_and_hidden_members(self):
        self.assertEqual(self.ui_status('CR100_UIGroupTargets'), 'v1|%s|' % self.vpatio.config.udn)
        with patch.object(self.vkitchen.state.backend, 'can_group_with', return_value=False):
            self.assertEqual(self.ui_status('CR100_UIGroupTargets'), 'v1|')
        with patch.object(self.vpatio.state.backend, 'group_members', return_value=[PATIO, 'HIDDEN']):
            self.assertEqual(self.ui_status('CR100_UIGroupTargets'), 'v1|')

    def test_clear_confirmation_protects_changes_even_after_a_background_refresh(self):
        import ui_events
        player = self.kitchen
        player.queue = [('x-file-cifs://music/%s.mp3' % i, '') for i in range(3)]
        player.queue_update = 74

        def confirm(ticket, request='clear.1', target=None, address='127.0.0.1'):
            wire = ui_events.encode_request(request, 'queue.clear', (target or self.vkitchen).config.udn,
                                            {'ticket': ticket})
            return self.house.ui_events.dispatch(wire, target or self.vkitchen, address).split('|')[2]

        def prompt():
            self.assertEqual(browse(self.vkitchen, 'Q:0')[0], 200)
            token = self.ui_status('CR100_UIClearQueue')
            self.assertRegex(token, r'^v1\|sonos\|[0-9a-f]{24}$')
            return token.split('|')[-1]

        stale = prompt()
        player.queue.append(('x-file-cifs://music/later.mp3', ''))
        player.queue_update += 1
        self.vkitchen.state.backend.queue_edited()
        self.assertEqual(browse(self.vkitchen, 'Q:0')[0], 200)
        self.assertEqual(confirm(stale), 'error')
        self.assertEqual(len(player.queue), 4)
        self.assertFalse(calls(player, 'RemoveTrackRangeFromQueue'))
        ticket = prompt()
        self.assertEqual(confirm(ticket, 'clear.2', self.vpatio), 'error')
        self.assertEqual(confirm(ticket, 'clear.3', address='127.0.0.2'), 'error')
        self.assertEqual(confirm(ticket, 'clear.4'), 'ok')
        self.assertFalse(player.queue)
        self.assertEqual(confirm(ticket, 'clear.4'), 'ok')  # same receipt
        self.assertEqual(confirm(ticket, 'clear.5'), 'error')
        self.assertFalse(calls(player, 'RemoveAllTracksFromQueue'))
        removals = calls(player, 'RemoveTrackRangeFromQueue')
        self.assertEqual(len(removals), 1)
        self.assertEqual((removals[0]['UpdateID'], removals[0]['NumberOfTracks']), ('75', '4'))

    def test_edit_menu_pins_the_original_song_across_background_refreshes(self):
        import ui_events
        player = self.kitchen
        items = [('x-file-cifs://music/%s.mp3' % i, '') for i in range(5)]
        player.queue = list(items)
        player.queue_update = 30

        def prompt():
            self.assertEqual(browse(self.vkitchen, 'Q:0')[0], 200)
            token = self.ui_status('CR100_UIEditQueue:2')
            self.assertRegex(token, r'^v1\|sonos\|[0-9a-f]{24}$')
            return token.split('|')[-1]

        def confirm(ticket, name, rid, row=2, **kw):
            params = dict(ticket=ticket, **kw)
            if row is not None: params['row'] = row
            wire = ui_events.encode_request('edit.' + str(rid), 'queue.' + name, self.vkitchen.config.udn, params)
            return self.house.ui_events.dispatch(wire, self.vkitchen, '127.0.0.1').split('|')[2]

        self.assertEqual(self.ui_status('CR100_UIEditQueue:2'), 'v1|unavailable|')
        for request, op, args in [(1, 'remove', {}), (2, 'move', {'before': 4})]:
            frozen = prompt()
            player.queue[1], player.queue[2] = player.queue[2], player.queue[1]
            player.queue_update += 1
            self.vkitchen.state.backend.queue_edited()
            self.assertEqual(browse(self.vkitchen, 'Q:0')[0], 200)
            self.assertEqual(confirm(frozen, op, request, **args), 'error')
            self.assertFalse(calls(player, 'RemoveTrackRangeFromQueue'))
            self.assertFalse(calls(player, 'ReorderTracksInQueue'))
        expired = prompt()
        with patch('controller_queue.time', monotonic=lambda: float('inf')):
            self.assertEqual(confirm(expired, 'remove', 10), 'error')
        self.assertEqual(confirm(prompt(), 'remove', 3, row=3), 'error')
        self.assertEqual(confirm(prompt(), 'clear', 4, row=None), 'error')
        self.assertEqual(confirm(prompt(), 'move', 5), 'error')
        self.assertEqual(confirm(prompt(), 'remove', 6, before=4), 'error')
        self.assertEqual(player.queue, items)
        ticket = prompt()
        self.assertEqual(confirm(ticket, 'move', 7, before=4), 'ok')
        self.assertEqual(confirm(ticket, 'move', 7, before=4), 'ok')
        self.assertEqual(confirm(ticket, 'remove', 8), 'error')
        self.assertEqual(player.queue, [items[i] for i in [0, 2, 1, 3, 4]])
        self.assertEqual(confirm(prompt(), 'remove', 9), 'ok')
        self.assertEqual(player.queue, [items[i] for i in [0, 1, 3, 4]])
        self.assertEqual(len(calls(player, 'RemoveTrackRangeFromQueue')), 1)
        self.assertEqual(len(calls(player, 'ReorderTracksInQueue')), 1)

    def test_negotiated_replace_never_preclears_or_reuses_permission(self):
        player = self.kitchen
        original = [('x-file-cifs://music/%s.mp3' % i, '') for i in range(3)]
        player.queue, player.queue_update = list(original), 155
        self.assertIn('|move|', self.ui_status('CR100_UIQueueInfo'))
        self.assertEqual(browse(self.vkitchen, 'A:ALBUM')[0], 200)
        def grant():
            token = self.ui_status('CR100_UIReplaceQueue')
            self.assertRegex(token, r'^v1\|1[0-5][0-9]{6}$')
            return token.split('|')[1]
        def replace(token, target=None):
            uri = 'x-rincon-playlist:%s#A:ALBUM/Album2' % self.vkitchen.config.udn
            return soap(target or self.vkitchen, AVT, 'AVTransport', 'AddURIToQueue',
                        f'<InstanceID>0</InstanceID><EnqueuedURI>{uri}</EnqueuedURI>'
                        '<EnqueuedURIMetaData></EnqueuedURIMetaData>'
                        f'<DesiredFirstTrackNumberEnqueued>{token}</DesiredFirstTrackNumberEnqueued>'
                        '<EnqueueAsNext>1</EnqueueAsNext>')
        self.assertEqual(replace('10000000')[0], 500)
        stale = grant()
        self.assertEqual(replace(stale, self.vpatio)[0], 500)
        player.queue_update += 1
        self.assertEqual(replace(stale)[0], 500)
        self.assertFalse(calls(player, 'AddURIToQueue'))
        refused = grant()
        player.reject['AddURIToQueue'] = 701
        self.assertEqual(replace(refused)[0], 500)
        del player.reject['AddURIToQueue']
        self.assertEqual(replace(refused)[0], 500)
        self.assertEqual(player.queue, original)
        self.assertFalse(calls(player, 'RemoveTrackRangeFromQueue'))
        success = grant()
        status, body = replace(success)
        self.assertEqual(status, 200, body)
        self.assertEqual(field(body, 'FirstTrackNumberEnqueued'), '1')
        self.assertEqual(field(body, 'NewQueueLength'), '1')
        self.assertEqual(len(calls(player, 'RemoveTrackRangeFromQueue')), 1)
        self.assertFalse(calls(player, 'RemoveAllTracksFromQueue') or calls(player, 'Play'))
        self.assertEqual(replace(success)[0], 500)
        self.assertEqual(len(player.queue), 1)
        self.assertIn('#A:ALBUM/Album2', player.queue[0][0])

    def test_verified_playlist_lifecycle_overwrite_and_events(self):
        player, v = self.kitchen, self.vkitchen
        player.queue = [('x-file-cifs://music/track.mp3', '')]
        queue = list(player.queue)
        def save(title, object_id=''):
            return soap(v, AVT, 'AVTransport', 'SaveQueue',
                        f'<InstanceID>0</InstanceID><Title>{html.escape(title)}</Title><ObjectID>{object_id}</ObjectID>')
        def title(value):
            return html.escape('<dc:title>' + html.escape(value) + '</dc:title>')
        def rename(old, new):
            return soap(v, CD, 'ContentDirectory', 'UpdateObject',
                        f'<ObjectID>SQ:1</ObjectID><CurrentTagValue>{title(old)}</CurrentTagValue>'
                        f'<NewTagValue>{title(new)}</NewTagValue>')[0]
        def delete():
            return soap(v, CD, 'ContentDirectory', 'DestroyObject', '<ObjectID>SQ:1</ObjectID>')[0]
        def read():
            status, body = browse(v, 'SQ:')
            self.assertEqual(status, 200)
            return field(body, 'UpdateID'), [row['title'] for row in sonos_upnp.parse_didl(field(body, 'Result'))]
        update, _ = read()
        status, body = save('Road Trip')
        self.assertEqual(status, 200, body)
        self.assertEqual(field(body, 'AssignedObjectID'), 'SQ:1')
        self.assertEqual(delete(), 500)  # never displayed
        new, titles = read()
        self.assertNotEqual(new, update)
        self.assertEqual(titles, ['Road Trip'])
        self.assertEqual(save('Road Trip')[0], 500)  # create must not silently overwrite
        self.assertEqual(save('Changed elsewhere', 'SQ:1')[0], 500)
        self.assertEqual(save('Road Trip', 'SQ:1')[0], 200)
        read()
        self.assertEqual(rename('Old', 'Mix'), 500)
        self.assertEqual(rename('Road Trip', 'Road & Rail'), 200)
        self.assertEqual(read()[1], ['Road & Rail'])
        self.assertIn('SQ:,', v.state.event_values('ContentDirectory')['ContainerUpdateIDs'])
        self.assertEqual(delete(), 200)
        self.assertEqual(read()[1], [])
        self.assertEqual(player.queue, queue)
        self.assertEqual(len(calls(player, 'DestroyObject')), 1)

    def test_delete_requires_unchanged_title_and_confirmed_absence(self):
        def row(title):
            return entry('SQ:7', title, 'SQ:', 'object.container.playlistContainer', container=True)
        self.fake.library['SQ:'] = [row('Before')]
        self.fake.library['SQ:7'] = []
        def delete():
            return soap(self.vkitchen, CD, 'ContentDirectory', 'DestroyObject', '<ObjectID>SQ:7</ObjectID>')[0]
        browse(self.vkitchen, 'SQ:')
        self.fake.library['SQ:'] = [row('After')]
        self.assertEqual(delete(), 500)
        self.assertFalse(calls(self.kitchen, 'DestroyObject'))
        self.backend.content.invalidate(KITCHEN, False)
        browse(self.vkitchen, 'SQ:')
        self.kitchen.do_DestroyObject = lambda _: {}  # acknowledged without a change
        self.assertEqual(delete(), 500)
        self.assertEqual(len(calls(self.kitchen, 'DestroyObject')), 1)
        browse(self.vkitchen, 'SQ:')
        self.kitchen.reject['DestroyObject'] = 701
        self.assertEqual(delete(), 500)
        self.assertIn('SQ:7', self.fake.library)

    def test_select_rejects_hidden_swap_and_never_plays_a_refused_track(self):
        player = self.kitchen
        player.queue = [('x-file-cifs://music/%s.mp3' % i, '') for i in range(6)]
        player.queue_update = 71
        player.uri = 'x-rincon-queue:%s#0' % KITCHEN
        player.transport, player.track_number = 'PAUSED_PLAYBACK', 2
        args = '<InstanceID>0</InstanceID><Unit>TRACK_NR</Unit><Target>5</Target>'
        def choose():
            return soap(self.vkitchen, AVT, 'AVTransport', 'Seek', args)[0]
        self.assertEqual(choose(), 500)
        self.assertEqual(browse(self.vkitchen, 'Q:0')[0], 200)
        self.assertEqual(self.ui_status('CR100_UIQueueCheck:2'), 'v1|ok|current|')
        self.assertEqual(self.ui_status('CR100_UIQueueCheck:5'), 'v1|ok|')
        player.queue[4], player.queue[5] = player.queue[5], player.queue[4]
        self.assertEqual(self.ui_status('CR100_UIQueueCheck:5'), 'v1|unavailable|')
        self.assertEqual(choose(), 500)  # even without a revision bump
        self.assertFalse(calls(player, 'Seek'))
        self.assertEqual(browse(self.vkitchen, 'Q:0')[0], 200)
        player.reject['Seek'] = 711
        self.assertEqual(choose(), 500)
        self.assertEqual(soap(self.vkitchen, AVT, 'AVTransport', 'Play',
                              '<InstanceID>0</InstanceID><Speed>1</Speed>')[0], 500)
        self.assertFalse(calls(player, 'Play'))
        del player.reject['Seek']
        self.assertEqual(browse(self.vkitchen, 'Q:0')[0], 200)
        self.assertEqual(choose(), 200)
        self.assertEqual(player.track_number, 5)
        self.assertEqual(player.transport, 'PAUSED_PLAYBACK')

    def test_move_uses_native_revision_and_checks_result_without_delete_add(self):
        player = self.kitchen
        original = [('x-file-cifs://music/%s.mp3' % i, '') for i in range(9)]
        player.queue, player.queue_update = list(original), 135
        args = ('<InstanceID>0</InstanceID><StartingIndex>9</StartingIndex>'
                '<NumberOfTracks>1</NumberOfTracks><InsertBefore>5</InsertBefore><UpdateID>0</UpdateID>')
        def move():
            return soap(self.vkitchen, AVT, 'AVTransport', 'ReorderTracksInQueue', args)[0]
        self.assertEqual(move(), 500)
        self.assertEqual(browse(self.vkitchen, 'Q:0')[0], 200)
        player.queue_update += 1
        self.assertEqual(move(), 500)
        self.assertFalse(calls(player, 'ReorderTracksInQueue'))
        self.assertEqual(browse(self.vkitchen, 'Q:0')[0], 200)
        self.assertEqual(move(), 200)
        self.assertEqual(player.queue, original[:4] + original[-1:] + original[4:8])
        self.assertEqual(calls(player, 'ReorderTracksInQueue')[-1]['UpdateID'], '136')
        self.assertEqual(browse(self.vkitchen, 'Q:0')[0], 200)
        player.do_ReorderTracksInQueue = lambda _: {}
        self.assertEqual(move(), 500)
        self.assertFalse(calls(player, 'RemoveTrackFromQueue') or calls(player, 'AddURIToQueue'))

    def test_local_track_identity_requires_the_speakers_own_queue(self):
        player = self.kitchen
        local = 'x-file-cifs://private-share/path/secret.mp3'
        player.transport, player.uri = 'PAUSED_PLAYBACK', 'x-rincon-queue:%s#0' % KITCHEN
        player.queue, player.track_number = [(local, '')], 1
        player.play_track_metadata('Test item', duration='0:01:20')
        avt, position = player.avt_values, player.do_GetPositionInfo
        player.avt_values = lambda: dict(avt(), CurrentTrackURI=local)
        player.do_GetPositionInfo = lambda args: dict(position(args), TrackURI=local)
        room = self.vkitchen.state.backend
        for source, expected in ((player.uri, 'x-file-cifs'), ('x-sonosapi-stream:s123?sid=254', 'http')):
            player.uri = source
            player.notify('AVTransport')
            self.assertTrue(wait_for(lambda: room.avt.get('CurrentTrackURI') == local and
                                     room.avt.get('AVTransportURI') == source))
            status, body = soap(self.vkitchen, AVT, 'AVTransport', 'GetPositionInfo', '<InstanceID>0</InstanceID>')
            self.assertEqual(status, 200)
            uri, metadata = field(body, 'TrackURI'), field(body, 'TrackMetaData')
            self.assertTrue(uri.startswith(expected + '://bridge.invalid/track/'), uri)
            self.assertIn(uri, metadata)
            self.assertNotIn('private-share', metadata)

    def test_rapid_toggle_uses_speaker_before_avt_event_and_never_replays(self):
        p = self.kitchen
        p.uri, p.transport = 'x-rincon-queue:%s#0' % KITCHEN, 'PAUSED_PLAYBACK'
        p.queue, p.track_number = [('x-file-cifs://music/local.mp3', '')], 1
        p.play_track_metadata('Local')
        p.notify('AVTransport')
        room = self.vkitchen.state.backend
        self.assertTrue(wait_for(lambda: room.local_queue_uri() == p.queue[0][0]))
        def action(name):
            return soap(self.vkitchen, AVT, 'AVTransport', name,
                        '<InstanceID>0</InstanceID>' + ('<Speed>1</Speed>' if name == 'Play' else ''))
        with patch.object(p, 'notify'):
            self.assertEqual(action('Play')[0], 200)
            status, body = action('GetTransportInfo')
            self.assertEqual(status, 200, body)
            self.assertEqual(field(body, 'CurrentTransportState'), 'PLAYING')
            p.queue[0] = ('x-file-cifs://music/other.mp3', '')
            self.assertEqual(action('GetTransportInfo')[0], 500)
            self.assertEqual(len(calls(p, 'Play')), 1)
            self.assertEqual(len(calls(p, 'Pause')), 0)

    def test_now_playing_from_the_player_with_its_art(self):
        self.kitchen.transport, self.kitchen.uri = 'PLAYING', 'x-rincon-queue:%s#0' % KITCHEN
        self.kitchen.queue = [('x-file-cifs://nas/%d.mp3' % n, '') for n in range(3)]
        self.kitchen.track_number, self.kitchen.position = 2, '0:01:00'
        self.kitchen.play_track_metadata('So What', 'Miles Davis', 'Kind of Blue', art='/getaa?u=so-what', duration='0:09:22')
        self.kitchen.notify('AVTransport')
        self.assertTrue(wait_for(lambda: field(soap(self.vkitchen, AVT, 'AVTransport', 'GetPositionInfo',
                                                    '<InstanceID>0</InstanceID>')[1], 'Track') == '2'))
        _, body = soap(self.vkitchen, AVT, 'AVTransport', 'GetPositionInfo', '<InstanceID>0</InstanceID>')
        self.assertEqual(field(body, 'TrackDuration'), '0:09:22')
        self.assertTrue('0:01:00' <= field(body, 'RelTime') <= '0:01:03', field(body, 'RelTime'))
        metadata = field(body, 'TrackMetaData')
        for text in ('So What', 'Miles Davis', 'Kind of Blue'): self.assertIn(text, metadata)
        art = re.search(r'<upnp:albumArtURI>([^<]+)<', metadata).group(1)
        connection = http.client.HTTPConnection('127.0.0.1', self.vkitchen.config.port, timeout=5)
        connection.request('GET', art); response = connection.getresponse(); data = response.read()
        self.assertEqual((response.status, data[:2]), (200, b'\xff\xd8'))
        _, body = soap(self.vkitchen, AVT, 'AVTransport', 'GetMediaInfo', '<InstanceID>0</InstanceID>')
        self.assertEqual(field(body, 'NrTracks'), '3')
        # A station: its stream title is artist - title, and the station shows as the album.
        self.kitchen.uri, self.kitchen.uri_metadata = 'x-sonosapi-stream:s123?sid=254', STATION_MD
        self.kitchen.play_track_metadata('s123', stream_content='Potlatch - After Rain', duration='0:00:00')
        self.kitchen.notify('AVTransport')
        self.assertTrue(wait_for(lambda: self.vkitchen.state.backend.track()[:3] == ('After Rain', 'Potlatch', 'Jazz FM')))

    def test_transport_goes_to_the_coordinator_and_volume_to_the_room(self):
        self.fake.regroup(PATIO, KITCHEN)
        self.assertTrue(wait_for(lambda: groups(self.house.topology()) == [['Kitchen', 'Patio'], ['Spare']]))
        self.kitchen.transport = 'PLAYING'
        self.kitchen.notify('AVTransport')
        self.assertTrue(wait_for(lambda: self.vpatio.state.backend.transport == 'PLAYING'))
        status, _ = soap(self.vpatio, AVT, 'AVTransport', 'Pause', '<InstanceID>0</InstanceID>')
        self.assertEqual(status, 200)
        self.assertEqual(len(calls(self.kitchen, 'Pause')), 1)
        self.assertEqual(calls(self.patio, 'Pause'), [])
        soap(self.vpatio, RC, 'RenderingControl', 'SetVolume',
             '<InstanceID>0</InstanceID><Channel>Master</Channel><DesiredVolume>30</DesiredVolume>')
        self.assertTrue(wait_for(lambda: self.patio.volume == 30))
        self.assertEqual(calls(self.kitchen, 'SetVolume'), [])

    def test_queue_metadata_supplies_count_when_renderer_omits_it(self):
        source = self.backend.content
        for count in (3, 0):
            self.kitchen.queue = [('x-file-cifs://share/%d.flac' % i, '') for i in range(count)]
            source.invalidate(KITCHEN, queue=True)
            row = source.metadata(KITCHEN, 'Q:0')
            self.assertEqual(row.child_count, count)
            self.assertIn('childCount="%d"' % count, source.didl([row], self.vkitchen.config.udn))

    def test_late_queue_page_does_not_poison_cache(self):
        import sonos_content
        original = sonos_content.soap
        self.kitchen.queue = [('http://music.invalid/old.mp3', '')]
        self.backend.on_content(KITCHEN, {'ContainerUpdateIDs': 'Q:0,30'})

        def delayed(*args, **kwargs):
            result = original(*args, **kwargs)
            if 'old.mp3' in result.get('Result', ''):
                self.kitchen.queue = [('http://music.invalid/new.mp3', '')]
                self.backend.on_content(KITCHEN, {'ContainerUpdateIDs': 'Q:0,31'})
            return result

        with patch.object(sonos_content, 'soap', delayed):
            for _ in range(2):
                status, body = browse(self.vkitchen, 'Q:0')
                self.assertEqual(status, 200)
                self.assertIn('new.mp3', field(body, 'Result'))
                self.assertNotIn('old.mp3', field(body, 'Result'))

    def test_library_events_reach_other_rooms_and_evict_cached_pages(self):
        self.house.library = ('sonos', KITCHEN)
        def playlist(name):
            self.fake.library['SQ:'] = [entry('SQ:1', name, 'SQ:', 'object.container.playlistContainer',
                                              container=True)]
        playlist('Before')
        self.assertIn('Before', field(browse(self.vpatio, 'SQ:')[1], 'Result'))
        playlist('After')
        self.backend.on_content(KITCHEN, {'ContainerUpdateIDs': 'SQ:,9,FV:2,6,A:,7',
                                          'SavedQueuesUpdateID': '9', 'SystemUpdateID': '12'})
        for player in (self.vpatio, self.spare):
            values = player.state.event_values('ContentDirectory')
            self.assertIn('SQ:,9', values['ContainerUpdateIDs'])
            self.assertEqual((values['SavedQueuesUpdateID'], values['SystemUpdateID']), ('9', '12'))
            body = browse(player, 'SQ:')[1]
            self.assertIn('After', field(body, 'Result'))
            self.assertEqual(field(body, 'UpdateID'), '9')
        self.backend.on_content(KITCHEN, {'SavedQueuesUpdateID': '10'})
        self.assertEqual(field(browse(self.vpatio, 'SQ:')[1], 'UpdateID'), '10')

    def test_remove_checks_native_revision_at_write_time(self):
        self.kitchen.queue = [('http://music.invalid/a.mp3', ''), ('http://music.invalid/b.mp3', '')]
        self.kitchen.queue_update = 47
        self.assertEqual(browse(self.vkitchen, 'Q:0')[0], 200)
        room = self.vkitchen.state.backend
        original = room.remove_track
        def race(number, revision):
            self.kitchen.queue.reverse()
            self.kitchen.queue_update += 1
            return original(number, revision)
        with patch.object(room, 'remove_track', race):
            status, _ = soap(self.vkitchen, AVT, 'AVTransport', 'RemoveTrackFromQueue',
                             '<InstanceID>0</InstanceID><ObjectID>Q:0/1</ObjectID><UpdateID>0</UpdateID>')
        self.assertEqual(status, 500)
        self.assertEqual(len(self.kitchen.queue), 2)
        self.assertEqual(calls(self.kitchen, 'RemoveTrackRangeFromQueue')[-1]['UpdateID'], '47')
        self.assertEqual(browse(self.vkitchen, 'Q:0')[0], 200)
        status, _ = soap(self.vkitchen, AVT, 'AVTransport', 'RemoveTrackFromQueue',
                         '<InstanceID>0</InstanceID><ObjectID>Q:0/1</ObjectID><UpdateID>0</UpdateID>')
        self.assertEqual(status, 200)
        self.assertEqual(self.kitchen.queue, [('http://music.invalid/a.mp3', '')])

    def test_equal_size_regroup_publishes_new_queue_update_id(self):
        from test_ha_backend import Events
        events = Events()
        self.addCleanup(events.close)
        self.assertEqual(self.vkitchen.state.backend.queue_token()[1:], self.vpatio.state.backend.queue_token()[1:])
        self.assertEqual(events.subscribe(self.vpatio, '/MediaRenderer/Queue/Event'), 200)
        before = field(events.get(), 'LastChange')
        self.fake.regroup(PATIO, KITCHEN)
        self.assertNotEqual(field(events.get(), 'LastChange'), before)

    def test_drop_leader_delegates_without_clearing_either_queue(self):
        self.kitchen.queue = [('x-file-cifs://library/one', '')]
        self.kitchen.track_number, self.kitchen.transport = 1, 'PLAYING'
        self.kitchen.uri = 'x-rincon-queue:' + KITCHEN + '#0'
        self.fake.regroup(PATIO, KITCHEN)
        self.assertTrue(wait_for(lambda: len(self.vkitchen.state.backend.group_members()) == 2))
        self.assertEqual(soap(self.vkitchen, AVT, 'AVTransport', 'BecomeCoordinatorOfStandaloneGroup',
                              '<InstanceID>0</InstanceID>')[0], 200)
        self.assertEqual(calls(self.kitchen, 'DelegateGroupCoordinationTo'),
                         [dict(InstanceID='0', NewCoordinator=PATIO, RejoinGroup='0')])
        self.assertEqual(self.fake.coordinator, {KITCHEN: KITCHEN, PATIO: PATIO})
        self.assertEqual(self.patio.queue, [('x-file-cifs://library/one', '')])
        self.assertEqual(self.patio.transport, 'PLAYING')
        self.assertFalse(calls(self.kitchen, 'BecomeCoordinatorOfStandaloneGroup'))
        for player in (self.kitchen, self.patio):
            self.assertFalse(calls(player, 'RemoveAllTracksFromQueue') or calls(player, 'SetAVTransportURI'))

    def test_drop_member_blocks_the_stock_followup_set_uri_and_clear(self):
        self.patio.queue = [('x-file-cifs://library/keep', '')]
        self.fake.regroup(PATIO, KITCHEN)
        self.assertTrue(wait_for(lambda: len(self.vpatio.state.backend.group_members()) == 2))
        avt = lambda action, args='': soap(self.vpatio, AVT, 'AVTransport', action,
                                             '<InstanceID>0</InstanceID>' + args)[0]
        self.assertEqual(avt('BecomeCoordinatorOfStandaloneGroup'), 200)
        self.assertEqual(avt('SetAVTransportURI', '<CurrentURI>x-rincon-queue:' + self.vpatio.config.udn
                             + '#0</CurrentURI><CurrentURIMetaData></CurrentURIMetaData>'), 500)
        self.assertEqual(avt('RemoveAllTracksFromQueue'), 500)
        self.assertEqual(self.patio.queue, [('x-file-cifs://library/keep', '')])
        self.assertFalse(calls(self.patio, 'RemoveAllTracksFromQueue') or calls(self.patio, 'SetAVTransportURI'))

    def test_drop_omitted_member_or_unconfirmed_reply_is_not_success(self):
        self.fake.regroup(PATIO, KITCHEN)
        self.assertTrue(wait_for(lambda: len(self.vkitchen.state.backend.group_members()) == 2))
        avt = lambda: soap(self.vkitchen, AVT, 'AVTransport', 'BecomeCoordinatorOfStandaloneGroup',
                           '<InstanceID>0</InstanceID>')[0]
        visible = self.house.udn_allowed
        with patch.object(self.house, 'udn_allowed', side_effect=lambda udn, address:
                          udn != self.vpatio.config.udn and visible(udn, address)):
            self.assertEqual(avt(), 500)
        self.assertFalse(calls(self.kitchen, 'DelegateGroupCoordinationTo'))
        self.kitchen.do_DelegateGroupCoordinationTo = lambda args: {}
        self.assertEqual(avt(), 500)
        self.assertEqual(len(calls(self.kitchen, 'DelegateGroupCoordinationTo')), 1)
        self.assertFalse(calls(self.kitchen, 'BecomeCoordinatorOfStandaloneGroup'))
        self.assertEqual(self.fake.coordinator[PATIO], KITCHEN)

    def test_saved_service_track_keeps_provider_uri_for_enqueue_only(self):
        original = 'x-sonos-http:fixture%3Atrack%3A42.flac?sid=123&flags=32&sn=1'
        self.fake.library['SQ:5'] = [entry('SQ:5/1', 'Item', 'SQ:5', res=original)]
        status, body = browse(self.vkitchen, 'SQ:5')
        self.assertEqual(status, 200)
        resource = ET.fromstring(field(body, 'Result')).find('.//{*}res')
        self.assertEqual(resource.get('protocolInfo'), 'sonos.com-http:*:audio/flac:*')
        self.assertTrue(resource.text.startswith('x-sonos-http:'))
        self.assertNotIn('sid=', resource.text)
        self.assertEqual(soap(self.vkitchen, AVT, 'AVTransport', 'AddURIToQueue',
                              '<InstanceID>0</InstanceID><EnqueuedURI>' + resource.text + '</EnqueuedURI>'
                              '<EnqueuedURIMetaData/><DesiredFirstTrackNumberEnqueued>0</DesiredFirstTrackNumberEnqueued>'
                              '<EnqueueAsNext>0</EnqueueAsNext>')[0], 200)
        self.assertEqual(calls(self.kitchen, 'AddURIToQueue')[-1]['EnqueuedURI'], original)
        self.assertFalse(calls(self.kitchen, 'SetAVTransportURI') or calls(self.kitchen, 'Play'))
        self.fake.library['SQ:5'] = [entry('SQ:5/1', 'Different', 'SQ:5', res=original.replace('42.', '43.'))]
        self.backend.content.playlists_changed(KITCHEN)
        self.assertEqual(browse(self.vkitchen, 'SQ:5')[0], 200)
        self.assertIsNone(self.backend.content.resolve(resource.text, '<item id="SQ:5/1"/>'))

    def test_grouping_goes_through_the_players(self):
        uri = 'x-rincon:' + self.vkitchen.config.udn
        status, _ = soap(self.vpatio, AVT, 'AVTransport', 'SetAVTransportURI',
                         f'<InstanceID>0</InstanceID><CurrentURI>{uri}</CurrentURI><CurrentURIMetaData></CurrentURIMetaData>')
        self.assertEqual(status, 200)
        self.assertEqual(calls(self.patio, 'SetAVTransportURI')[-1]['CurrentURI'], 'x-rincon:' + KITCHEN)
        self.assertTrue(wait_for(lambda: groups(self.house.topology()) == [['Kitchen', 'Patio'], ['Spare']]))
        self.assertFalse(self.house.join(self.spare.config.udn, self.vkitchen.config.udn))   # simulated room
        status, _ = soap(self.vpatio, AVT, 'AVTransport', 'BecomeCoordinatorOfStandaloneGroup', '<InstanceID>0</InstanceID>')
        self.assertEqual(status, 200)
        self.assertTrue(wait_for(lambda: groups(self.house.topology()) == [['Kitchen'], ['Patio'], ['Spare']]))

    def test_find_prefix_forwards_to_the_library_and_returns_the_browse_revision(self):
        called = []
        def find(args):
            called.append(args)
            return {'StartingIndex': '117', 'UpdateID': '42'}
        self.kitchen.do_FindPrefix = find
        status, listing = browse(self.vkitchen, 'A:ALBUM', count=1)
        self.assertEqual(status, 200)
        status, body = soap(self.vkitchen, CD, 'ContentDirectory', 'FindPrefix',
                            '<ObjectID>A:ALBUM</ObjectID><Prefix>T</Prefix>')
        self.assertEqual(status, 200, body)
        self.assertEqual(called, [{'ObjectID': 'A:ALBUM', 'Prefix': 'T'}])
        self.assertEqual(field(body, 'StartingIndex'), '117')
        self.assertEqual(field(body, 'UpdateID'), field(listing, 'UpdateID'))

    def test_music_menu_pages_from_the_player_and_plays_as_sonos_does(self):
        status, body = browse(self.vkitchen, 'A:ALBUM')
        self.assertEqual((status, field(body, 'NumberReturned'), field(body, 'TotalMatches')), (200, '100', '150'))
        _, body = browse(self.vkitchen, 'A:ALBUM', start=100)
        self.assertEqual(field(body, 'NumberReturned'), '50')
        album = ET.fromstring(field(body, 'Result'))[0]
        res = album.find('{urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/}res').text
        self.assertEqual(res, 'x-rincon-playlist:%s#A:ALBUM/Album100' % self.vkitchen.config.udn)   # the virtual player's
        status, body = soap(self.vkitchen, AVT, 'AVTransport', 'AddURIToQueue',
                            f'<InstanceID>0</InstanceID><EnqueuedURI>{html.escape(res)}</EnqueuedURI><EnqueuedURIMetaData></EnqueuedURIMetaData>'
                            '<DesiredFirstTrackNumberEnqueued>0</DesiredFirstTrackNumberEnqueued><EnqueueAsNext>0</EnqueueAsNext>')
        self.assertEqual((status, field(body, 'NewQueueLength')), (200, '1'))
        self.assertEqual(calls(self.kitchen, 'AddURIToQueue')[-1]['EnqueuedURI'],
                         'x-rincon-playlist:%s#A:ALBUM/Album100' % KITCHEN)              # the real player's
        _, body = browse(self.vkitchen, 'Q:0')
        self.assertEqual(field(body, 'TotalMatches'), '1')
        # A favourite plays at once, with the player's own URI and metadata.
        _, body = browse(self.vkitchen, 'FV:2')
        result = field(body, 'Result')
        self.assertIn('<upnp:albumArtURI>/art/', result)
        self.assertIn(RADIO_PREFIX, result)
        uri = re.search(r'<res protocolInfo="[^"]*">([^<]+)<', result).group(1)
        status, _ = soap(self.vkitchen, AVT, 'AVTransport', 'SetAVTransportURI',
                         f'<InstanceID>0</InstanceID><CurrentURI>{uri}</CurrentURI><CurrentURIMetaData></CurrentURIMetaData>')
        self.assertEqual(status, 200)
        played = calls(self.kitchen, 'SetAVTransportURI')[-1]
        self.assertEqual(played['CurrentURI'], 'x-sonosapi-stream:s123?sid=254')
        self.assertIn('R:0/0/1', played['CurrentURIMetaData'])
        self.assertEqual(len(calls(self.kitchen, 'Play')), 1)
        # The bridge's own top entries where a player has none.
        status, body = browse(self.vkitchen, 'AI:', 'BrowseMetadata')
        self.assertEqual(status, 200)
        self.assertIn('Line-In', field(body, 'Result'))

    def test_forwarded_replacement_removes_old_prefix_at_confirmed_revision(self):
        from sonos_smapi import NativeSmapiPlan
        room = self.backend.room(KITCHEN)
        room.add_to_queue('http://music/old-a', '')
        room.add_to_queue('http://music/old-b', '')
        revision = self.kitchen.queue_update
        room.play_native_smapi(NativeSmapiPlan((QueueItem('http://music/new', ''),), False, 'Test'))
        self.assertEqual(self.kitchen.queue, [('http://music/new', '')])
        removal, = calls(self.kitchen, 'RemoveTrackRangeFromQueue')
        self.assertEqual(int(removal['UpdateID']), revision + 1)
        self.assertEqual(self.kitchen.transport, 'PLAYING')

    def test_music_service_items_are_queued_as_share_links(self):
        room = self.vkitchen.state.backend
        room.play_provider('spotify:album:6wiUBliPe76YAVpNEdidpY', 'album')
        added = calls(self.kitchen, 'AddURIToQueue')[-1]
        self.assertEqual(added['EnqueuedURI'], 'x-rincon-cpcontainer:1004206cspotify%3aalbum%3a6wiUBliPe76YAVpNEdidpY')
        self.assertIn('id="00040000spotify%3aalbum%3a6wiUBliPe76YAVpNEdidpY"', added['EnqueuedURIMetaData'])
        self.assertIn('SA_RINCON2311_X_#Svc2311-0-Token', added['EnqueuedURIMetaData'])
        self.assertEqual([name for name, _ in self.kitchen.calls if name in ('AddURIToQueue', 'SetAVTransportURI', 'Seek', 'Play')],
                         ['AddURIToQueue', 'SetAVTransportURI', 'Seek', 'Play'])
        # Without an account on the first service number, the US one is tried.
        self.kitchen.refuse_service = 2311
        result = room.enqueue_provider('spotify:track:2qs5ZcLByNTctJKbhAZ9JE', 'music')
        tried = calls(self.kitchen, 'AddURIToQueue')[-2:]
        self.assertEqual([a['EnqueuedURI'] for a in tried], ['spotify%3atrack%3a2qs5ZcLByNTctJKbhAZ9JE'] * 2)
        self.assertIn('SA_RINCON3079_', tried[1]['EnqueuedURIMetaData'])
        self.assertEqual(result['NewQueueLength'], '2')

    def test_another_provider_plays_and_enqueues_through_its_registered_adapter(self):
        prepared = []
        class LibraryAdapter:
            def prepare(self, uri, kind):
                prepared.append((uri, kind))
                if not uri.startswith('library:album:') or kind != 'album':
                    raise BackendError('Expected a library album')
                return [QueueItem('x-library:' + uri.removeprefix('library:'),
                                  '<library-account>example</library-account>')]

        self.backend.playback_adapters.register('library', LibraryAdapter())
        room = self.vkitchen.state.backend
        self.kitchen.queue = [('http://music.invalid/existing.mp3', '')]
        room.play_provider('library:album:blue', 'album')
        self.assertEqual(self.kitchen.queue, [('x-library:album:blue',
                                              '<library-account>example</library-account>')])
        self.assertEqual(self.kitchen.transport, 'PLAYING')
        result = room.enqueue_provider('library:album:green', 'album', as_next=True)
        self.assertEqual(result, {'FirstTrackNumberEnqueued': '2', 'NumTracksAdded': '1', 'NewQueueLength': '2'})
        self.assertEqual(calls(self.kitchen, 'AddURIToQueue')[-1]['EnqueueAsNext'], '1')
        self.assertEqual(self.kitchen.queue[-1][0], 'x-library:album:green')
        self.assertEqual(prepared, [('library:album:blue', 'album'), ('library:album:green', 'album')])

    def test_invalid_or_unsupported_provider_items_preserve_the_existing_queue(self):
        room = self.vkitchen.state.backend
        original = [('http://music.invalid/existing.mp3', 'existing metadata')]
        self.kitchen.queue = list(original)
        self.kitchen.transport = 'PAUSED_PLAYBACK'
        mutations = {'RemoveAllTracksFromQueue', 'AddURIToQueue', 'SetAVTransportURI', 'Seek', 'Play'}
        for uri, kind, message in (
                ('unknown:album:blue', 'album', 'not supported'),
                ('spotify:artist:example', 'music', 'Not a supported Spotify item'),
                ('spotify:album:example', 'music', 'does not match')):
            for operation in (room.play_provider, room.enqueue_provider):
                with self.subTest(uri=uri, operation=operation.__name__):
                    with self.assertRaisesRegex(BackendError, message): operation(uri, kind)
                    self.assertEqual(self.kitchen.queue, original)
                    self.assertEqual(self.kitchen.transport, 'PAUSED_PLAYBACK')
        self.assertEqual([name for name, _ in self.kitchen.calls if name in mutations], [])

    def test_adapter_validation_finishes_before_replacing_the_queue(self):
        class BrokenAdapter:
            def prepare(self, uri, kind):
                yield QueueItem('http://music.invalid/first.mp3', '')
                raise BackendError('The rest of this album cannot be resolved')

        self.backend.playback_adapters.register('broken', BrokenAdapter())
        self.kitchen.queue = [('http://music.invalid/existing.mp3', '')]
        with self.assertRaisesRegex(BackendError, 'cannot be resolved'):
            self.vkitchen.state.backend.play_provider('broken:album:example', 'album')
        self.assertEqual(self.kitchen.queue, [('http://music.invalid/existing.mp3', '')])
        self.assertEqual(calls(self.kitchen, 'RemoveAllTracksFromQueue'), [])
        self.assertEqual(calls(self.kitchen, 'AddURIToQueue'), [])

    def test_changes_made_elsewhere_arrive_as_events(self):
        self.kitchen.volume = 44
        self.kitchen.notify('RenderingControl')
        self.assertTrue(wait_for(lambda: field(soap(self.vkitchen, RC, 'RenderingControl', 'GetVolume',
                                                    '<InstanceID>0</InstanceID><Channel>Master</Channel>')[1],
                                               'CurrentVolume') == '44', timeout=3))
        version = self.vkitchen.state.backend.queue_version()
        self.kitchen.queue_update += 1
        self.kitchen.notify('ContentDirectory')
        self.assertTrue(wait_for(lambda: self.vkitchen.state.backend.queue_version() > version, timeout=3))

    def connect_line_in(self):
        self.kitchen.line_in_connected = True
        self.kitchen.line_in_name = 'Turntable & CD'
        self.backend.speaker(KITCHEN).audio_checked = False
        self.backend.read_audio_in(self.backend.speaker(KITCHEN))
        self.assertTrue(wait_for(lambda: len(self.backend.line_in_sources()) == 1), self.logs)

    def test_line_in_discovery_tracks_the_connection_and_name(self):
        self.connect_line_in()
        self.assertEqual(self.backend.line_in_sources(), [
            {'id': KITCHEN, 'name': 'Turntable & CD', 'room_name': 'Kitchen',
             'icon': 'AudioComponent', 'uri': 'x-rincon-stream:' + KITCHEN}])
        self.kitchen.line_in_name = 'Tape Deck'
        self.kitchen.notify('AudioIn')
        self.assertTrue(wait_for(lambda: self.backend.line_in_sources()[0]['name'] == 'Tape Deck'))
        # A Browse item and a named input still exist after unplugging; GENA is authoritative.
        self.kitchen.line_in_connected = False
        self.kitchen.notify('AudioIn')
        self.assertTrue(wait_for(lambda: self.backend.line_in_sources() == []))
        self.assertTrue(sonos_upnp.read_line_in(self.kitchen.base)['name'])

    def test_line_in_browsing_and_playback_translate_the_source_uuid(self):
        self.connect_line_in()
        uri = 'x-rincon-stream:' + self.vkitchen.config.udn
        status, body = browse(self.vkitchen, 'AI:')
        self.assertEqual((status, field(body, 'NumberReturned'), field(body, 'TotalMatches')), (200, '1', '1'))
        node = sonos_upnp.parse_didl(field(body, 'Result'))[0]
        self.assertEqual(node['res'], uri)
        self.assertEqual(node['id'], 'AI:0')
        self.assertEqual(node['title'], 'Turntable & CD')
        self.assertEqual(node['class'], 'object.item.audioItem')
        status, body = browse(self.vpatio, 'AI:')
        self.assertEqual((status, field(body, 'TotalMatches')), (200, '0'))
        for player in (self.vkitchen, self.vpatio):
            status, _ = soap(player, AVT, 'AVTransport', 'SetAVTransportURI',
                             '<InstanceID>0</InstanceID><CurrentURI>%s</CurrentURI><CurrentURIMetaData/>' % uri)
            self.assertEqual(status, 200)
            real = self.kitchen if player is self.vkitchen else self.patio
            self.assertEqual(calls(real, 'SetAVTransportURI')[-1]['CurrentURI'], 'x-rincon-stream:' + KITCHEN)
            self.backend.read(self.backend.speaker(real.uuid))
            _, position = soap(player, AVT, 'AVTransport', 'GetPositionInfo', '<InstanceID>0</InstanceID>')
            self.assertEqual(field(position, 'TrackURI'), uri)
            self.assertEqual(field(position, 'RelTime'), 'NOT_IMPLEMENTED')
            self.assertEqual(sonos_upnp.parse_didl(field(position, 'TrackMetaData'))[0]['title'], 'Turntable & CD')
        self.assertEqual(self.vkitchen.state.event_values('AudioIn')['Playing'], '1')
        self.assertEqual(self.vpatio.state.event_values('AudioIn')['LineInConnected'], '0')

    def test_line_in_pause_key_stops_and_play_resumes_the_selected_input(self):
        self.connect_line_in()
        uri = 'x-rincon-stream:' + self.vkitchen.config.udn
        status, body = soap(self.vpatio, AVT, 'AVTransport', 'SetAVTransportURI',
                            '<InstanceID>0</InstanceID><CurrentURI>%s</CurrentURI><CurrentURIMetaData/>' % uri)
        self.assertEqual(status, 200, body)
        self.backend.read(self.backend.speaker(PATIO))
        status, body = soap(self.vpatio, AVT, 'AVTransport', 'GetCurrentTransportActions', '<InstanceID>0</InstanceID>')
        self.assertEqual(status, 200, body)
        self.assertIn('Pause', field(body, 'Actions').split(','))
        status, body = soap(self.vpatio, AVT, 'AVTransport', 'Pause', '<InstanceID>0</InstanceID>')
        self.assertEqual(status, 200, body)
        self.assertTrue(calls(self.patio, 'Stop'))
        self.assertEqual(calls(self.patio, 'Pause'), [])
        self.backend.read(self.backend.speaker(PATIO))
        self.assertEqual(self.vpatio.state.backend.transport, 'STOPPED')
        self.assertEqual(self.vpatio.state.backend.line_in_source(), KITCHEN)
        status, body = soap(self.vpatio, AVT, 'AVTransport', 'Play', '<InstanceID>0</InstanceID><Speed>1</Speed>')
        self.assertEqual(status, 200, body)
        self.assertTrue(calls(self.patio, 'Play'))
        self.assertEqual(calls(self.patio, 'RemoveAllTracksFromQueue'), [])

    def test_expired_audio_in_subscription_hides_the_source_until_recovered(self):
        self.connect_line_in()
        subscription = self.backend.speaker(KITCHEN).audio_subscription
        subscription.expires = time.monotonic() - 1
        self.assertEqual(self.backend.line_in_sources(), [])
        subscription.expires = time.monotonic() + 1800
        self.assertEqual(len(self.backend.line_in_sources()), 1)

    def test_line_in_without_track_metadata_and_playing_on_another_player(self):
        self.connect_line_in()
        for player, room in ((self.kitchen, self.vkitchen.state.backend),
                             (self.patio, self.vpatio.state.backend)):
            player.uri = 'x-rincon-stream:' + KITCHEN
            player.transport = 'PLAYING'
            player.track_metadata, player.track_duration, player.position = 'NOT_IMPLEMENTED', 'NOT_IMPLEMENTED', 'NOT_IMPLEMENTED'
            player.notify('AVTransport')
            self.assertTrue(wait_for(lambda: room.line_in_source() == KITCHEN))
            self.assertEqual(room.track(), ('Turntable & CD', '', 'Kitchen', '', None))
            self.assertEqual(room.position(), 0)
            self.assertEqual(room.capabilities(), frozenset())
            self.assertEqual(room.queue_numbers(), (1, 1))
            room.pause()
            self.assertEqual(player.calls[-1][0], 'Stop')

    def test_tv_input_shows_tv_not_the_player_uuid(self):
        # A soundbar playing its TV input reports its own UUID as the track title.
        room = self.vkitchen.state.backend
        self.kitchen.uri = 'x-sonos-htastream:' + KITCHEN + ':spdif'
        self.kitchen.transport = 'PLAYING'
        self.kitchen.actions = 'Set, Stop, Play'
        self.kitchen.track_metadata = DIDL_OPEN + entry('-1', KITCHEN, '-1', 'object.item.audioItem') + '</DIDL-Lite>'
        self.kitchen.track_duration = '0:00:00'
        self.kitchen.notify('AVTransport')
        self.assertTrue(wait_for(lambda: room.tv_source() == KITCHEN), self.logs)
        self.assertEqual(room.track(), ('TV', '', 'Kitchen', '', None))
        self.assertEqual(room.position(), 0)
        self.assertEqual(room.queue_numbers(), (1, 1))
        self.assertNotIn('seek', room.capabilities())
        self.assertNotIn(KITCHEN, room.values(self.vkitchen.config.udn)['CurrentTrackMetaData'])
        room.pause()
        self.assertEqual(self.kitchen.calls[-1][0], 'Stop')

    def test_select_line_in_uses_the_source_uuid_and_destination_coordinator(self):
        self.connect_line_in()
        self.fake.regroup(PATIO, KITCHEN)
        self.assertTrue(wait_for(lambda: self.backend.coordinator_of(PATIO) == KITCHEN))
        self.vpatio.state.backend.play_line_in(KITCHEN)
        self.assertEqual(calls(self.kitchen, 'SetAVTransportURI')[-1],
                         {'InstanceID': '0', 'CurrentURI': 'x-rincon-stream:' + KITCHEN, 'CurrentURIMetaData': ''})
        self.assertEqual(calls(self.patio, 'SetAVTransportURI'), [])
        self.assertEqual(calls(self.kitchen, 'AddURIToQueue'), [])
        self.assertEqual(len(calls(self.kitchen, 'Play')), 1)
        self.kitchen.line_in_connected = False
        self.kitchen.notify('AudioIn')
        self.assertTrue(wait_for(lambda: self.backend.line_in_sources() == []))
        with self.assertRaises(sonos_backend.BackendError): self.vpatio.state.backend.play_line_in(KITCHEN)

    def test_removed_input_player_is_no_longer_discovered(self):
        self.connect_line_in()
        self.backend.apply_topology([(PATIO, [PATIO])],
                                    {PATIO: {'base': self.patio.base, 'name': 'Patio', 'icon': ''}})
        self.assertEqual(self.backend.line_in_sources(), [])
        self.assertIsNone(self.backend.speaker(KITCHEN))


class AlbumArtFetch(unittest.TestCase):
    def setUp(self):
        self.backend = object.__new__(sonos_backend.SonosBackend)

    def test_non_http_schemes_and_missing_hosts_never_reach_the_opener(self):
        for picture in ('file:///etc/hostname', 'ftp://speaker/picture', 'data:image/png,test',
                        'http:///picture', '/getaa', 'https:picture'):
            with self.subTest(picture=picture), patch('sonos_backend.urllib.request.urlopen') as open_url:
                with self.assertRaises(ValueError): self.backend.fetch(picture)
                open_url.assert_not_called()

    def test_http_and_https_art_keep_the_existing_limit_and_timeout(self):
        for picture in ('http://speaker/getaa', 'https://speaker/getaa'):
            with self.subTest(picture=picture), patch('sonos_backend.urllib.request.urlopen') as open_url:
                open_url.return_value.__enter__.return_value.read.return_value = b'picture'
                self.assertEqual(self.backend.fetch(picture), b'picture')
                open_url.assert_called_once_with(picture, timeout=10)
                open_url.return_value.__enter__.return_value.read.assert_called_once_with(sonos_backend.ART_LIMIT)


class SpeakerReadFailures(unittest.TestCase):
    def setUp(self):
        self.fake = fake_sonos.FakeHousehold()
        self.real = self.fake.add(KITCHEN, 'Kitchen')
        self.addCleanup(self.fake.close)
        self.logs = []
        self.backend = sonos_backend.SonosBackend(log=self.logs.append)
        self.backend.listener.start()
        self.addCleanup(self.backend.close)
        self.speaker = sonos_backend.Speaker(KITCHEN, self.real.base, 'Kitchen')
        self.speaker.audio_checked = True
        self.backend.speakers[KITCHEN] = self.speaker
        self.backend.groups = [(KITCHEN, [KITCHEN])]
        self.backend.read(self.speaker)
        self.real.reject['GetTransportInfo'] = 501

    def read_at(self, now):
        with patch('sonos_backend.time.monotonic', return_value=now):
            self.backend.read(self.speaker)

    def test_one_failed_read_keeps_the_selected_room(self):
        self.read_at(100)
        available, pending = self.backend.selection_snapshot()
        self.assertEqual(available, {'sonos:' + KITCHEN: 'Kitchen'})
        self.assertEqual(pending, {})
        self.assertEqual(self.speaker.failures, 1)
        self.assertEqual(len([entry for entry in self.logs if entry['event'] == 'sonos-read-failed']), 1)

    def test_withdrawal_requires_both_the_count_and_duration(self):
        for now in (100, 101, 102, 119):
            self.read_at(now)
            self.assertTrue(self.speaker.available)
        self.read_at(120)
        self.assertFalse(self.speaker.available)
        self.assertEqual(self.backend.selection_snapshot(), ({}, {}))

    def test_two_failures_over_twenty_seconds_keep_the_room(self):
        self.read_at(100)
        self.read_at(125)
        self.assertTrue(self.speaker.available)
        self.read_at(126)
        self.assertFalse(self.speaker.available)

    def test_a_success_resets_the_failure_window(self):
        self.read_at(100)
        self.read_at(110)
        self.real.reject.clear()
        self.read_at(120)
        self.assertEqual((self.speaker.failures, self.speaker.failed_since), (0, None))
        self.real.reject['GetTransportInfo'] = 501
        self.read_at(121)
        self.read_at(130)
        self.assertTrue(self.speaker.available)
        self.assertEqual(self.speaker.failed_since, 121)

    def test_events_reset_the_failure_window(self):
        for callback, values in (
                (self.backend.on_avt, {'LastChange': '<Event><InstanceID val="0"><TransportState val="PLAYING"/></InstanceID></Event>'}),
                (self.backend.on_rendering, {'LastChange': '<Event><InstanceID val="0"><Volume channel="Master" val="20"/></InstanceID></Event>'}),
                (self.backend.on_content, {'ContainerUpdateIDs': 'Q:0,1'}),
                (self.backend.on_audio_in, {'LineInConnected': '0'})):
            with self.subTest(event=callback.__name__):
                self.read_at(100)
                self.read_at(110)
                callback(KITCHEN, values)
                self.assertEqual((self.speaker.failures, self.speaker.failed_since), (0, None))
                self.read_at(125)
                self.assertTrue(self.speaker.available)

    def test_topology_events_reset_the_reporting_players_failure_window(self):
        self.read_at(100)
        self.read_at(110)
        self.backend.topology_base = self.real.base
        self.backend.on_topology({'ZoneGroupState': self.fake.zone_group_state()})
        self.assertEqual((self.speaker.failures, self.speaker.failed_since), (0, None))
        self.read_at(125)
        self.assertTrue(self.speaker.available)

    def test_failing_players_are_polled_even_with_healthy_subscriptions(self):
        self.speaker.subscriptions = [SimpleNamespace(healthy=True)]
        self.addCleanup(self.speaker.subscriptions.clear)
        self.read_at(100)
        with patch('sonos_backend.time.monotonic', return_value=104):
            self.assertEqual(self.backend.due(), [self.speaker])

    def test_topology_removal_is_immediate_during_the_grace_period(self):
        self.read_at(100)
        self.backend.apply_topology([], {})
        self.assertIsNone(self.backend.speaker(KITCHEN))
        self.assertEqual(self.backend.selection_snapshot(), ({}, {}))


class ConnectState(unittest.TestCase):
    """Connect keeps a session URI while GetPositionInfo changes the song."""

    def setUp(self):
        self.backend = object.__new__(sonos_backend.SonosBackend)
        self.backend.lock, self.backend.wake = threading.RLock(), threading.Event()
        self.backend.listeners, self.backend.log = [], lambda record: None
        self.backend.groups = [(KITCHEN, [KITCHEN])]
        self.backend.settings = None
        self.speaker = sonos_backend.Speaker(KITCHEN, 'http://127.0.0.1:1400', 'Kitchen')
        self.backend.speakers = {KITCHEN: self.speaker}
        self.speaker.position_at = time.monotonic()
        self.speaker.volume, self.speaker.available = 20, True
        self.uri = 'x-sonos-vli:RINCON_SESSION:2,spotify,context-hash'
        self.speaker.avt = {
            'TransportState': 'PLAYING', 'AVTransportURI': self.uri,
            'CurrentTrackURI': self.uri, 'CurrentTrack': '1', 'NumberOfTracks': '1',
            'CurrentTrackDuration': '0:03:00', 'CurrentPlayMode': 'NORMAL',
            'CurrentTransportActions': 'Play,Pause,Stop,Next,Previous,Seek',
            'AVTransportURIMetaData': DIDL_OPEN + entry('context', 'Spotify', '-1',
                'object.item.audioItem.linein') + '</DIDL-Lite>',
            'CurrentTrackMetaData': self.metadata('First song', 'First artist', 'First album'),
        }
        # Exercise the real revision-aware URL mapping without starting a fetch.
        art = ArtStore(self.backend)
        self.backend.art = SimpleNamespace(path_for=lambda picture, *, revision=None:
            art.path_for(picture, prefetch=False, revision=revision))
        self.room = sonos_backend.SonosRoom(self.backend, KITCHEN)

    @staticmethod
    def metadata(title, artist, album):
        return DIDL_OPEN + entry('-1', title, '-1', artist=artist, album=album,
            art='/getaa?spotify=current') + '</DIDL-Lite>'

    def event(self, **values):
        change = '<Event><InstanceID val="0">%s</InstanceID></Event>' % ''.join(
            '<%s val="%s"/>' % (key, html.escape(str(value), quote=True)) for key, value in values.items())
        self.backend.on_avt(KITCHEN, {'LastChange': change})

    def test_connect_song_metadata_wins_over_spotify_context_and_changes_art_revision(self):
        first = self.room.track()
        self.assertEqual(first[:3], ('First song', 'First artist', 'First album'))
        first_values = self.room.values('VIRTUAL')
        metadata = self.metadata('Second song', 'Second artist', 'Second album')
        self.event(CurrentTrackMetaData=metadata)
        second = self.room.track()
        self.assertEqual(second[:3], ('Second song', 'Second artist', 'Second album'))
        self.assertEqual(self.room.avt['CurrentTrackURI'], self.uri)
        self.assertNotEqual(first[3], second[3])  # same source art URL, new song
        second_values = self.room.values('VIRTUAL')
        self.assertNotEqual(first_values['CurrentTrackURI'], second_values['CurrentTrackURI'])
        self.assertIn('Second artist', second_values['CurrentTrackMetaData'])
        self.assertNotIn('First song', second_values['CurrentTrackMetaData'])

    def test_untagged_http_stream_uses_av_transport_uri_metadata_and_art(self):
        http_uri = 'http://172.24.0.165:8765/page.wav?t=123'
        self.speaker.avt.update({
            'AVTransportURI': http_uri,
            'CurrentTrackURI': http_uri,
            'AVTransportURIMetaData': DIDL_OPEN + entry(
                '-1', 'Intercom Page', '-1', artist='FreePBX',
                art='http://172.24.0.165:8765/art.jpg') + '</DIDL-Lite>',
            'CurrentTrackMetaData': DIDL_OPEN + entry('-1', 'page.wav?t=123', '-1') + '</DIDL-Lite>',
        })
        track = self.room.track()
        self.assertEqual(track[:3], ('Intercom Page', 'FreePBX', ''))
        self.assertTrue(track[3].startswith('/art/'))
        values = self.room.values('VIRTUAL')
        self.assertIn('Intercom Page', values['CurrentTrackMetaData'])
        self.assertIn('FreePBX', values['CurrentTrackMetaData'])
        self.assertIn('<upnp:albumArtURI>/art/', values['CurrentTrackMetaData'])

    def test_stop_timeout_requires_positive_readback_without_replaying_stop(self):
        for reply in ({'CurrentTransportState': 'STOPPED'}, {'CurrentTransportState': 'PLAYING'},
                      {}, sonos_upnp.UPnPFault('GetTransportInfo')):
            timeout = sonos_upnp.UPnPFault('Stop', detail='timed out')
            timeout.__cause__ = TimeoutError()
            with self.subTest(reply=reply), patch('sonos_backend.soap', side_effect=[timeout, reply]) as send:
                if reply == {'CurrentTransportState': 'STOPPED'}:
                    self.room.stop()
                else:
                    with self.assertRaisesRegex(BackendError, 'Stop failed'):
                        self.room.stop()
                self.assertEqual([c.args[2] for c in send.call_args_list], ['Stop', 'GetTransportInfo'])
                self.assertEqual(send.call_args.args[0], self.speaker.base)
                self.assertEqual(send.call_args.kwargs['timeout'], 1)
        with patch('sonos_backend.soap', side_effect=sonos_upnp.UPnPFault('Stop', 701)) as send:
            with self.assertRaises(BackendError):
                self.room.stop()
            send.assert_called_once()

    def test_position_reconciliation_recovers_missing_track_event_without_reentry(self):
        # A phone advances the track, but no GENA metadata event arrives.
        metadata = self.metadata('Recovered song', 'Recovered artist', 'Recovered album')
        response = {'Track': '1', 'TrackDuration': '0:04:00', 'TrackURI': self.uri,
                    'TrackMetaData': metadata, 'RelTime': '0:00:12'}
        notifications = []
        self.backend.listeners.append(lambda key: notifications.append((key, self.room.position())))
        with patch('sonos_backend.soap', return_value=response) as read:
            self.backend.read_position(self.speaker)
            self.assertEqual(read.call_count, 1)
            self.assertEqual(self.room.track()[:3], ('Recovered song', 'Recovered artist', 'Recovered album'))
            self.assertEqual(self.room.avt['CurrentTrackDuration'], '0:04:00')
            self.assertEqual(len(notifications), 1)
            self.assertEqual(notifications[0][0], KITCHEN)
            self.assertTrue(12 <= notifications[0][1] < 13)
            # A position-only change must not generate an endless state publish.
            response['RelTime'] = '0:00:13'
            self.backend.read_position(self.speaker)
            self.assertEqual(len(notifications), 1)

    def test_failed_transition_position_read_preserves_sample_and_throttles_retries(self):
        self.speaker.position, self.speaker.position_at = 20, 49999
        with patch('sonos_backend.time.monotonic', return_value=50000) as clock, \
             patch('sonos_backend.soap', side_effect=[sonos_upnp.UPnPFault('GetPositionInfo'),
                                                     {'RelTime': '0:00:04'}]) as read:
            self.event(CurrentTrackURI='new', CurrentTrackDuration='0:00:00')
            self.assertEqual(self.room.position(), 21)
            self.assertEqual(self.room.position(), 21)
            self.assertEqual(read.call_count, 1)
            clock.return_value += sonos_backend.POSITION_TTL
            self.assertEqual(self.room.position(), 4)
            self.assertEqual(read.call_count, 2)

    def test_no_initial_sample_does_not_interpolate_from_boot(self):
        self.speaker.position_at = None
        with patch('sonos_backend.soap', side_effect=sonos_upnp.UPnPFault('GetPositionInfo')):
            self.assertEqual(self.room.position(), 0)

    def test_regroup_equal_queues_notifies_once_per_coordinator_change(self):
        patio = sonos_backend.Speaker(PATIO, 'http://127.0.0.1:1401', 'Patio')
        patio.avt = dict(self.speaker.avt, CurrentTrackURI='different')
        self.backend.speakers[PATIO] = patio
        changes = []
        self.backend.content = SimpleNamespace(queue_changed=changes.append)
        version = self.room.queue_version()
        changes.clear()
        self.backend.groups = [(PATIO, [PATIO, KITCHEN])]
        self.assertEqual(self.room.queue_version(), version + 1)
        self.assertEqual(self.room.queue_version(), version + 1)
        self.assertEqual(changes, [KITCHEN])

    def test_consecutive_paused_seeks_refresh_from_renderer_instead_of_using_old_sample(self):
        self.speaker.avt['TransportState'] = 'PAUSED_PLAYBACK'
        self.speaker.position, self.speaker.position_retry_at = 9, time.monotonic() + 60
        positions = iter([28, 20])
        calls = []
        def request(base, service, action, args, *extra):
            calls.append((action, dict(args).get('Target')))
            if action == 'Seek': return {}
            self.assertEqual(action, 'GetPositionInfo')
            return {'RelTime': '0:00:%02d' % next(positions)}
        with patch.object(sonos_backend, 'soap', side_effect=request):
            self.room.seek(29)
            self.assertEqual(self.room.position(), 28)
            self.room.action('AVTransport', 'Seek', {'Unit': 'TIME_DELTA', 'Target': '-0:00:08'})
            self.assertEqual(self.room.position(), 20)
            self.assertEqual(self.room.position(), 20)
        self.assertEqual(calls, [('Seek', '0:00:29'), ('GetPositionInfo', None),
                                 ('Seek', '0:00:20'), ('GetPositionInfo', None)])

    def test_paused_position_only_poll_notifies_once(self):
        self.speaker.avt['TransportState'] = 'PAUSED_PLAYBACK'
        self.speaker.position = 9
        changes = []
        self.backend.listeners.append(changes.append)
        def request(base, service, action, args, *extra):
            return {'GetTransportInfo': {'CurrentTransportState': 'PAUSED_PLAYBACK'},
                    'GetPositionInfo': {'RelTime': '0:00:17', **{
                        source: self.speaker.avt[target] for source, target in sonos_backend.POSITION_FIELDS}},
                    'GetMediaInfo': {'NrTracks': '1', 'CurrentURI': self.uri,
                                     'CurrentURIMetaData': self.speaker.avt['AVTransportURIMetaData']},
                    'GetTransportSettings': {'PlayMode': 'NORMAL'},
                    'GetCurrentTransportActions': {'Actions': self.speaker.avt['CurrentTransportActions']},
                    'GetVolume': {'CurrentVolume': '20'}, 'GetMute': {'CurrentMute': '0'}}[action]
        with patch.object(self.backend, 'read_audio_in'), patch.object(sonos_backend, 'soap', side_effect=request):
            self.backend.read(self.speaker)
            self.backend.read(self.speaker)
        self.assertEqual(changes, [KITCHEN])

    def test_signed_delta_seek_uses_current_position_and_clamps_to_track(self):
        self.speaker.position = 90
        with patch('sonos_backend.soap', return_value={}) as call:
            for unit, target, expected in (
                    ('TIME_DELTA', '-0:00:10', '0:01:20'), ('TIME_DELTA', '+0:00:10', '0:01:40'),
                    ('TIME_DELTA', '-0:01:10', '0:00:20'), ('TIME_DELTA', '-1:00:10', '0:00:00'),
                    ('TIME_DELTA', '0:02:00', '0:03:00'), ('REL_TIME', '0:00:10', '0:00:10')):
                with self.subTest(unit=unit, target=target):
                    self.room.action('AVTransport', 'Seek', {'Unit': unit, 'Target': target})
                    call.assert_called_with(self.speaker.base, 'AVTransport', 'Seek',
                                            [('InstanceID', 0), ('Unit', 'REL_TIME'), ('Target', expected)])

    def test_real_player_dlna_seek_action_enables_seek(self):
        # Exact strings read from an S1 ZP80 and an S2 player on a Spotify queue.
        for actions, expected in (
                ('Set, Stop, Pause, Play, X_DLNA_SeekTime, Next, X_DLNA_SeekTrackNr', {'seek', 'next'}),
                ('Set, Stop, Pause, Play, X_DLNA_SeekTime, Previous, X_DLNA_SeekTrackNr', {'seek', 'previous'}),
                ('Set, Stop, Pause, Play, X_DLNA_SeekTime, Next, Previous, X_DLNA_SeekTrackNr',
                 {'seek', 'next', 'previous'}),
                ('Set, Stop, Play', set())):
            with self.subTest(actions=actions):
                self.speaker.avt['CurrentTransportActions'] = actions
                self.assertEqual(self.room.capabilities(), frozenset(expected))
                self.assertEqual('Seek' in self.room.transport_actions().split(','), 'seek' in expected)

    def test_partial_track_transitions_coalesce_a_prompt_metadata_read(self):
        for index in range(2, 20):
            self.event(CurrentTrack=index)
        self.assertEqual(len(self.speaker.refresh_at), 1)
        self.assertLessEqual(self.speaker.refresh_at[0] - time.monotonic(), sonos_backend.REFRESH_AFTER[0])
        self.assertTrue(self.backend.wake.is_set())


class Protocol(unittest.TestCase):
    def test_topology_leaves_out_hidden_players(self):
        groups_, zones = sonos_upnp.parse_topology(
            '<ZoneGroupState><ZoneGroups><ZoneGroup Coordinator="B" ID="B:1">'
            '<ZoneGroupMember UUID="A" Location="http://10.0.0.5:1400/xml/device_description.xml" ZoneName="Den"/>'
            '<ZoneGroupMember UUID="B" Location="http://10.0.0.6:1400/xml/device_description.xml" ZoneName="TV">'
            '<Satellite UUID="C" Location="http://10.0.0.7:1400/x.xml" ZoneName="TV" Invisible="1"/></ZoneGroupMember>'
            '<ZoneGroupMember UUID="D" Location="http://10.0.0.8:1400/x.xml" ZoneName="Sub" Invisible="1"/>'
            '</ZoneGroup><ZoneGroup Coordinator="E" ID="E:1"><ZoneGroupMember UUID="E" Location="http://10.0.0.9:1400/x.xml"'
            ' ZoneName="Boost" IsZoneBridge="1"/></ZoneGroup></ZoneGroups></ZoneGroupState>')
        self.assertEqual(groups_, [('B', ['B', 'A'])])
        self.assertEqual({u: z['base'] for u, z in zones.items()}, {'A': 'http://10.0.0.5:1400', 'B': 'http://10.0.0.6:1400'})

    def test_events_and_discovery_answers(self):
        self.assertEqual(sonos_upnp.last_change('<Event><InstanceID val="0"><Volume channel="Master" val="12"/>'
                                                '<Volume channel="LF" val="100"/><Mute channel="Master" val="1"/>'
                                                '</InstanceID></Event>'), {'Volume': '12', 'Mute': '1'})
        self.assertEqual(sonos_upnp.container_updates('Q:0,7,FV:2,3'), {'Q:0': 7, 'FV:2': 3})
        answer = 'HTTP/1.1 200 OK\r\nLOCATION: http://10.0.0.130:1400/xml/device_description.xml\r\nUSN: uuid:%s::urn:x\r\n'
        self.assertEqual(sonos_upnp.search_response(answer % KITCHEN), 'http://10.0.0.130:1400')
        self.assertIsNone(sonos_upnp.search_response(answer % 'RINCON_02690000000101400'))   # the bridge's own

    def test_config_names_rooms_from_the_players(self):
        fake = fake_sonos.FakeHousehold()
        fake.add(KITCHEN, 'Kitchen')
        try:
            config = Path(tempfile.mkdtemp()) / 'config.json'
            config.write_text(json.dumps({'sonos': {'hosts': [fake.players[KITCHEN].base]},
                                          'rooms': [{'backend': 'sonos', 'id': KITCHEN}, {'name': 'Spare'}],
                                          'music_menu': {'library': {'backend': 'sonos', 'id': KITCHEN}}}))
            names, refs, slots, connected = zoneplayers.load_rooms(config, lambda record: None)
            try:
                self.assertEqual((names, refs), (['Kitchen', 'Spare'], [('sonos', KITCHEN), None]))
                self.assertEqual(zoneplayers.library_ref(config), ('sonos', KITCHEN))
            finally:
                for backend in connected.values(): backend.close()
        finally:
            fake.close()


if __name__ == '__main__':
    unittest.main(verbosity=2)
