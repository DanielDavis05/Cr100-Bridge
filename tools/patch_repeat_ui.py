#!/usr/bin/env python3
"""Build the Repeat Track / Repeat Queue UI from a local RE100 R29 release.

Input and output are separate directories. Only the two Flash movies change.
No firmware image, signing material or controller connection is required.
"""
import argparse
import hashlib
from pathlib import Path
import struct
import zlib

import patch_controller_settings_ui as avm

MOVIES = {
    'MainUI.swf': '7075d5f2dc5331fd61f053c65e13689db1a30eaed0aa8f95d5faf1d1a9b58894',
    'MainUI-smooth.swf': '48b9f5a56c7373cfec416bde933c1dad0ac1c3871babfbf03022601055ff766c',
}
MENU = 'SpotifyUI_getPlayModeMenuData'
SAVE = 'SpotifyUI_savePlayModeMenuChange'
ICON = 'NowPlayingPanel_setPlayModeUI'
EQ, NOT = avm.action(0x49), avm.action(0x12)
v, lit, member, call = avm.var, avm.literal, avm.member, avm.call
TRACK, OFF = '@QueueRepeatOne', '@QueueRepeatOff'


def menu():
    # Runs after the stock AVTransport has populated the arrays and before
    # the optional Spotify preference. Preserve crossfade and stock actions.
    labels, data = member(v('menuData'), 'labels'), member(v('menuData'), 'data')
    props = member(member(v('this'), 'room'), 'SystemProperties')
    c = avm.Code().add(avm.local('repeat', call(props, 'getString', lit('CR100_UIRepeat'))))
    for state in ('one', 'off', 'all'):
        c.add(v('repeat') + lit(state) + EQ).jump('supported', True)
    c.jump('done').label('supported')
    c.add(labels + avm.action(0x44) + lit('string') + EQ + NOT).jump('arrays', True)
    c.add(avm.setmember(v('menuData'), 'labels', call(labels, 'split', lit('\n'))))
    c.label('arrays').add(avm.local('i', lit(0)))
    c.label('loop').add(v('i') + member(data, 'length') + avm.action(0x48) + NOT).jump('append', True)
    row = data + v('i') + avm.action(0x4e)
    label = labels + v('i') + avm.action(0x4e)
    for mode, old, new in [('REPEAT_ALL', 'Repeat', 'Repeat Queue'),
                           ('SHUFFLE', 'Shuffle-Repeat', 'Shuffle-Repeat Queue')]:
        c.add(row + lit(mode) + EQ + label + lit(old) + EQ + avm.action(0x11) + NOT).jump(mode, True)
        c.add(labels + v('i') + lit(new) + avm.action(0x4f)).label(mode)
    c.add(avm.setvar('i', v('i') + avm.action(0x50))).jump('loop')
    c.label('append').add(v('repeat') + lit('one') + EQ).jump('off', True)
    for target, text, value in [('on', 'Repeat Track', TRACK), ('off', 'Turn Repeat Track Off', OFF)]:
        c.label(target).add(avm.discard(call(labels, 'push', lit(text))))
        c.add(avm.discard(call(data, 'push', lit(value)))).jump('done')
    return c.label('done').bytes()


def save():
    c = avm.Code()
    for token, mode in ((TRACK, 'one'), (OFF, 'off')):
        c.add(v('value') + lit(token) + EQ).jump(mode, True)
    c.jump('stock')
    for mode in ('one', 'off'):
        c.label(mode).add(avm.local('args', lit('repeat=' + mode))).jump('send')
    c.label('send').add(avm.local('room', avm.fncall('ZoneGroups_GetCurrentMasterZP')))
    c.add(v('room') + NOT).jump('changed', True)
    c.add(member(v('room'), 'UDN') + member(member(v('this'), 'room'), 'UDN') + EQ + NOT).jump('changed', True)
    props = member(v('room'), 'SystemProperties')
    c.add(avm.local('current', call(props, 'getString', lit('CR100_UIRepeat'))))
    c.add(v('value') + lit(OFF) + EQ + NOT).jump('enable', True)
    c.add(v('current') + lit('one') + EQ).jump('apply', True).jump('changed')
    c.label('enable')
    for mode in ('all', 'off'):
        c.add(v('current') + lit(mode) + EQ).jump('apply', True)
    c.jump('changed')
    c.label('apply').add(avm.setmember(v('_global'), 'BridgeUI_deferredOwner', v('this')))
    c.add(avm.discard(avm.fncall('BridgeUI_send', lit('queue.repeat.set'), member(v('room'), 'UDN'), v('args'))))
    c.add(avm.setmember(v('_global'), 'BridgeUI_deferredOwner', lit(None))).add(avm.ret(lit(True)))
    c.label('changed').add(avm.setmember(v('this'), 'message', lit('Playback changed. Reopen Play Mode.')))
    return c.add(avm.ret(lit(True))).label('stock').bytes()


def tag(code, body):
    return avm.u16((code << 6) | 63) + avm.u32(len(body)) + body


def repeat_bitmap():
    # 21 by 13 pixels in the existing status slot. Repeat and Autoplay
    # are mutually exclusive, so no additional panel space is required.
    rows = (
        '               #     ',
        '   ##############    ',
        '  ###############>   ',
        ' ##       ##   #     ',
        ' ##      ###         ',
        ' ##       ##      ## ',
        ' ##       ##      ## ',
        ' ##       ##      ## ',
        '          ##      ## ',
        '     #   ####     ## ',
        '   <###############  ',
        '    ##############   ',
        '     #               ',
    )
    assert all(len(line) == 21 for line in rows)
    pixels = b''.join(b'\xff\x12\x60\x92' if ch != ' ' else bytes(4) for ch in ''.join(rows))
    return avm.u16(940) + b'\x05' + avm.u16(21) + avm.u16(13) + zlib.compress(pixels, 9)


class RepeatUI(avm.Patcher):
    def __init__(self):
        self.replacements = {}
        self.modified = []

    def replace_body(self, name, body):
        if name not in (MENU, SAVE, ICON):
            return self.actions(body)
        self.modified.append(name)
        if name == MENU:
            # The stock getMenuData call ends at the first Pop.
            end = next(record.end for record in avm.records(body) if record.code == 0x17)
            return body[:end] + menu() + body[end:]
        if name == SAVE:
            return save() + body
        # Reuse the panel's deferred icon update and single property read.
        # The existing 'active'/'armed' branches stay intact.
        old = lit('CR100_SpotifyAutoplayNow')
        new = lit('CR100_UIPlaybackIcon')
        anchor = v('cfwApValue') + lit('armed') + EQ
        if body.count(old) != 1 or body.count(anchor) != 1:
            raise ValueError('Unexpected R29 icon callback')
        check = avm.Code().add(v('cfwApValue') + lit('one') + EQ + NOT).jump('normal', True)
        check.add(avm.setvar('cfwApState', lit('ONE'))).label('normal')
        # Stock animation knows only the four legacy modes. Preserve the
        # shuffle glyph alongside the new track-repeat icon.
        prefix = avm.Code().add(v('playMode') + lit('SHUFFLE_REPEAT_ONE') + EQ + NOT).jump('done', True)
        prefix.add(avm.setvar('playMode', lit('SHUFFLE_NOREPEAT'))).label('done')
        return prefix.bytes() + relocate(body, {body.index(old): (len(old), new),
                                                body.index(anchor): (0, check.bytes())})

    def resources(self, movie):
        # Clone the 21x13 clipped bitmap shape using new character IDs.
        pos = 8 + (5 + (movie[8] >> 3) * 4 + 7) // 8 + 4
        shape = None
        while pos < len(movie):
            start = pos
            header = struct.unpack_from('<H', movie, pos)[0]
            pos += 2
            code, size = header >> 6, header & 63
            if size == 63:
                size = struct.unpack_from('<I', movie, pos)[0]
                pos += 4
            payload = movie[pos:pos + size]
            pos += size
            if code == 22 and payload[:2] == avm.u16(907):
                shape = avm.u16(941) + payload[2:].replace(avm.u16(906), avm.u16(940), 1)
            if code == 39 and payload[:2] == avm.u16(908):
                if shape is None or payload[-2:] != bytes(2):
                    raise ValueError('Unexpected R29 icon sprite')
                frames = int.from_bytes(payload[2:4], 'little')
                extra = tag(28, avm.u16(1)) + tag(43, b'ONE\0') + tag(26, b'\x06\x01\x00' + avm.u16(941) + b'\0')
                extra += avm.u16(64) * (frames // 3)
                sprite = payload[:2] + avm.u16(frames + frames // 3) + payload[4:-2] + extra + bytes(2)
                return movie[:start] + tag(36, repeat_bitmap()) + tag(22, shape) + tag(39, sprite) + movie[pos:]
        raise ValueError('Missing R29 icon sprite')

    def patch(self, source):
        if hashlib.sha256(source).hexdigest() not in MOVIES.values():
            raise ValueError('Expected an unmodified R29 movie')
        before, _ = avm.inspect(source)
        end = 8 + (5 + (source[8] >> 3) * 4 + 7) // 8 + 4
        movie = self.resources(source[:end] + self.tags(source[end:]))
        movie = movie[:4] + avm.u32(len(movie)) + movie[8:]
        after, _ = avm.inspect(movie)
        if sorted(self.modified) != sorted((MENU, SAVE, ICON)) or len(before) != len(after) or any(
                a != b and a[0] not in self.modified for a, b in zip(before, after)):
            raise ValueError('Unexpected function changes')
        return movie


def relocate(body, edits):
    records, offsets, output = avm.records(body), {}, bytearray()
    for record in records:
        offsets[record.start] = len(output)
        length, insertion = edits.get(record.start, (0, b''))
        output += insertion + body[record.start + length:record.end]
    offsets[len(body)] = len(output)
    for record in records:
        if record.code in (0x99, 0x9d):
            target = record.end + struct.unpack('<h', record.payload)[0]
            end = offsets[record.start] + 5
            struct.pack_into('<h', output, end - 2, offsets[target] - end)
    return bytes(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    built = {}
    for name, digest in MOVIES.items():
        original = (args.source / name).read_bytes()
        if hashlib.sha256(original).hexdigest() != digest:
            parser.error('Unexpected R29 source for ' + name)
        built[name] = RepeatUI().patch(original)
    args.output.mkdir(parents=True, exist_ok=True)
    if any((args.output / name).exists() for name in built):
        parser.error('Choose a new output directory to preserve the existing movies')
    for name, movie in built.items():
        with (args.output / name).open('xb') as target:
            target.write(movie)
        print(hashlib.sha256(movie).hexdigest(), name)


if __name__ == '__main__':
    main()
