#!/usr/bin/env python3
"""Offline tests for the provider-neutral bridge queue."""
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bridge_queue import BridgeQueue, QueueEntry


def entries(*titles):
    return [QueueEntry('spotify', 'spotify:track:%022d' % i, title, 'Artist %s' % title)
            for i, title in enumerate(titles)]


class BridgeQueueTests(unittest.TestCase):
    def test_add_reports_sonos_enqueue_results(self):
        queue = BridgeQueue()
        self.assertEqual(queue.numbers(), (0, 0))
        self.assertEqual(queue.add(entries('a', 'b')),
                         {'FirstTrackNumberEnqueued': '1', 'NumTracksAdded': '2', 'NewQueueLength': '2'})
        queue.select(1)
        result = queue.add(entries('c'), as_next=True)
        self.assertEqual(result['FirstTrackNumberEnqueued'], '2')
        self.assertEqual([e.title for e in queue.snapshot()], ['a', 'c', 'b'])
        self.assertEqual(queue.numbers(), (1, 3))

    def test_move_preserves_the_playing_occurrence_and_shuffle_permutation(self):
        q = BridgeQueue(random.Random(10))
        q.add(entries('a', 'b', 'a', 'c', 'd'))
        q.select(3)
        q.set_mode(True, 'all')
        old = q.snapshot()
        permutation = [old[i] for i in q.order]
        q.move(2, 2, 6)
        self.assertEqual(q.snapshot(), [old[i] for i in (0, 3, 4, 1, 2)])
        self.assertIs(q.current, old[2])
        self.assertEqual(q.numbers(), (5, 5))
        self.assertEqual([q.entries[i] for i in q.order], permutation)
        q.move(4, 2, 2)
        self.assertEqual(q.snapshot(), old)
        self.assertEqual(q.numbers(), (3, 5))

    def test_insert_before_cursor_keeps_current_track(self):
        queue = BridgeQueue()
        queue.add(entries('a', 'b', 'c'))
        queue.select(3)
        queue.remove(1)
        self.assertEqual(queue.current.title, 'c')
        self.assertEqual(queue.numbers(), (2, 2))
        queue.remove(2)
        self.assertEqual(queue.current.title, 'b')
        queue.clear()
        self.assertIsNone(queue.current)
        self.assertEqual(queue.numbers(), (0, 0))

    def test_advance_and_repeat(self):
        queue = BridgeQueue()
        queue.replace(entries('a', 'b'))
        self.assertEqual(queue.advance().title, 'b')
        self.assertFalse(queue.has_next())
        self.assertIsNone(queue.advance())
        queue.set_mode(False, 'all')
        self.assertEqual(queue.advance().title, 'a')
        queue.set_mode(False, 'one')
        self.assertEqual(queue.advance(finished=True).title, 'a')
        self.assertEqual(queue.advance().title, 'b')     # an explicit Next still moves on

    def test_back_stays_on_first(self):
        queue = BridgeQueue()
        queue.replace(entries('a', 'b'))
        self.assertEqual(queue.back().title, 'a')
        queue.select(2)
        self.assertEqual(queue.back().title, 'a')

    def test_shuffle_visits_every_track_once(self):
        queue = BridgeQueue(rng=random.Random(4))
        queue.replace(entries(*'abcdef'))
        queue.set_mode(True, 'off')
        seen = [queue.current.title]
        while (entry := queue.advance()) is not None: seen.append(entry.title)
        self.assertEqual(sorted(seen), list('abcdef'))
        self.assertEqual([e.title for e in queue.snapshot()], list('abcdef'))   # display order kept

    def test_replace_under_shuffle_and_insert_next_preserve_play_order(self):
        queue = BridgeQueue(rng=random.Random(4))
        queue.set_mode(True, 'off')
        queue.replace(entries(*'abc'))
        self.assertEqual(queue.order[0], 0)
        second = queue.advance().title
        remaining = queue.entries[queue.order[-1]].title
        queue.add(entries('x', 'y'), as_next=True)
        queue.add(entries('z'))
        self.assertEqual(queue.current.title, second)
        restored = BridgeQueue()
        self.assertTrue(restored.restore(queue.export()))
        self.assertEqual(restored.order, queue.order)
        self.assertEqual(restored.advance().title, 'x')
        self.assertEqual([queue.advance().title for _ in range(4)], ['x', 'y', remaining, 'z'])
        self.assertIsNone(queue.advance())
        self.assertEqual(sorted(queue.order), list(range(6)))

    def test_remove_preserves_played_and_unplayed_shuffle_order(self):
        for explicit in (False, True):
            for slot in range(5):
                with self.subTest(explicit=explicit, slot=slot):
                    queue = BridgeQueue(rng=random.Random(4))
                    queue.replace(entries(*'12345'))
                    queue.set_mode(True, 'off')
                    self.assertEqual([queue.current.title, queue.advance().title, queue.advance().title],
                                     ['1', '4', '2'])
                    if explicit: queue.add(entries('X'), as_next=True)
                    order = [queue.entries[i] for i in queue.order]
                    removed = order[slot]
                    remaining = [row for row in order[2:] if row is not removed]
                    version = queue.version
                    queue.remove(queue.order[slot] + 1)
                    self.assertEqual(queue.version, version + 1)
                    self.assertEqual(queue.explicit_order, explicit)
                    self.assertEqual([queue.entries[i] for i in queue.order],
                                     [row for row in order if row is not removed])
                    restored = BridgeQueue()
                    self.assertTrue(restored.restore(queue.export()))
                    for viewed in (queue, restored):
                        tail = [viewed.current]
                        while (entry := viewed.advance()) is not None: tail.append(entry)
                        self.assertEqual(tail, remaining)

    def test_staging_does_not_change_shuffle_or_random_generator(self):
        queue = BridgeQueue(rng=random.Random(7))
        queue.replace(entries(*'1234'))
        queue.set_mode(True, 'all')
        queue.add(entries('X'), as_next=True)
        before, rng = queue.export(), queue.rng.getstate()
        candidate = queue.copy()
        candidate.add(entries(*'abc'))
        candidate.advance()
        candidate.remove(1)
        self.assertEqual(queue.export(), before)
        self.assertEqual(queue.rng.getstate(), rng)
        self.assertEqual(candidate.version, queue.version + 2)

    def test_invalid_replace_preserves_queue(self):
        queue = BridgeQueue()
        queue.replace(entries('a'))
        for bad in ([], entries('b') * 1001):
            with self.assertRaises(ValueError): queue.replace(bad)
            self.assertEqual(queue.current.title, 'a')
            self.assertEqual(queue.version, 1)

    def test_locate_follows_speaker_forward(self):
        queue = BridgeQueue()
        queue.replace(entries('Intro', 'Song', 'Intro'))
        queue.select(2)
        self.assertTrue(queue.locate('intro', 'Artist Intro'))
        self.assertEqual(queue.numbers()[0], 3)
        self.assertFalse(queue.locate('Unknown'))
        self.assertEqual(queue.numbers()[0], 3)
        # Bose SoundTouch through Home Assistant reports "Artist - Title".
        self.assertTrue(queue.locate('Artist Song - Song', 'Artist Song'))
        self.assertEqual(queue.numbers()[0], 2)

    def test_invalid_numbers_rejected(self):
        queue = BridgeQueue()
        queue.add(entries('a'))
        for number in (0, 2, '1'):
            with self.assertRaises(ValueError): queue.select(number)
        with self.assertRaises(ValueError): queue.add([])


if __name__ == '__main__':
    unittest.main()
