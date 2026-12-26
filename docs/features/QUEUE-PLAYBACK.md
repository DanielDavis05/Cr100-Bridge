# Queue, repeat and Spotify Autoplay

To play a Spotify selection once and then hear recommendations, open **Play Mode**,
choose **Normal** or **Shuffle**, and turn **Spotify Autoplay** on. On an older
CR100, **Repeat** and **Shuffle-Repeat** both loop the whole queue. Check the
coordinator's `repeat` attribute in Home Assistant if the first song comes back.

## What plays next

| Room setting | When a song ends | At the end of the selection |
| --- | --- | --- |
| Repeat Track | Play the same occurrence again | Stay on that song |
| Repeat Queue | Advance in queue order | Wrap to the beginning, reshuffling when appropriate |
| Repeat off, Autoplay off | Advance in queue order | Stop |
| Repeat off, Autoplay on | Advance in queue order | Continue with recommendations for eligible Spotify playback |

Shuffle affects order independently of repeat. **Next** is an explicit skip.
For a one-song queue both repeat modes sound the same until you add a second
song. Repeat takes priority over Autoplay. Changing repeat leaves the saved
household Autoplay preference intact. Changing that preference sends no play,
seek or repeat command and leaves the Spotify account's settings alone.

- **Play Now** on one track selects just that song. Selecting an album or
  playlist plays the collection. **Play from here** selects the chosen occurrence
  and the following tracks. **Queue from here** appends that same range. These
  two actions validate the displayed album or playlist again and support up to
  1,000 tracks. Duplicate occurrences remain distinct.
- **Add to Queue** and **Play Next** take priority over recommendations.
  During a recommendation, allow it to finish or press **Next**. Previously
  played rows can remain visible. The bridge keeps recommendations outside
  the explicit queue.
- Bridge-managed continuation requires a Spotify-only selection. A mixed
  queue plays its explicit tracks and stops with repeat off. Start a fresh
  Spotify selection to resume Autoplay. Radio, line-in, AirPlay and external
  Spotify sessions keep their own playback controls.

## Differences between speakers

**Sonos, directly or through Home Assistant.** For bridge-managed Autoplay the
bridge uses the verified Sonos coordinator. A single track is staged in the
native queue before the previous rows are removed. If Sonos explicitly rejects
all encodings for that track, the bridge can fall back to one finite Connect
track. A lost acknowledgement never triggers that fallback. An ordinary HA
room without a verified local Sonos endpoint keeps its available HA controls.

Before removing a track the bridge checks the page seen by that controller
against the current queue. Direct Sonos and Home Assistant rooms with a
verified native endpoint also send the speaker's queue revision with the
removal. Home Assistant's ordinary removal service only accepts a position.
The bridge blocks competing edits to the same group while it reads the queue
again and submits that position. An external app can still change the queue
between the final check and the call.
If the bridge reports a changed queue, browse it again before retrying.

For native queue replacements the bridge checks the old tracks and the new
selection before removing anything. An interrupted operation may leave the
staged tracks in the queue if it cannot safely undo the addition. Check the
visible queue before adding the same selection again.

The bridge reads the speaker's play mode again at the end of the queue.
An unknown mode blocks continuation. A stopped player showing row one at
zero after finishing the last song can be reporting a normal Sonos rewind.
A player already *playing* row one stays in control. The visible last row alone
does not prove a shuffled queue has finished. The bridge checks for a natural
end, pending additions and changes of source before starting a recommendation.
A finite Connect recommendation on Sonos supports Repeat Track. A request
to repeat the entire queue requires returning to queue playback.

**Other speakers through Home Assistant.** The bridge keeps the visible queue.
On a Spotify Connect receiver, Spotify advances the list and decides which
related songs play. The bridge supplies repeat and shuffle flags and chooses
the Autoplay context when it sends the list. A changed preference can require
a new selection on that route. Adding music during recommendations requires
a matching active Spotify receiver and a current queue revision. An edit that
would displace explicit tracks from the 80-entry Connect window is refused.
Speakers that only report titles can be slow to show a change or ambiguous
when successive songs have identical metadata.

On a URL relay, the bridge chooses the next track and can request Spotify
recommendations with the playback sign-in. There can be a pause while a
recommendation loads. If playback stops or the selection changes during
the lookup, the old result is discarded. A newly queued song wins over it.
See [non-Sonos playback](NON-SONOS-PLAYBACK.md) for setup.

## Controller build

The optional RE100 R29 UI patch labels the legacy queue-repeat choices and
adds **Repeat Track** or **Turn Repeat Track Off** on supported sources. The
Now Playing icon shows a loop with a 1 during track repeat. The infinity
icon shows when Autoplay is armed or playing recommendations.

The patcher accepts the two original R29 movies and writes new files to a
separate directory. Run it from the repository root with local release files.

```sh
python3 tools/patch_repeat_ui.py /path/to/re100-r29 runs/queue-ui/r29-repeat
CR100_R29_DIR=/path/to/re100-r29 python3 -m pytest -q tools/test_repeat_ui.py
```

These are unsigned UI movies. Packaging, signing and installing the controller
update are separate steps. The bridge can report and apply Repeat One over
AVTransport before the controller update is installed.

The room-scoped UI event is `queue.repeat.set` with one `repeat` parameter
(`off`, `one` or `all`). The inert `CR100_UIRepeat` read returns one of those
values or `unavailable`. `CR100_UIPlaybackIcon` returns `one`, `armed`, `active`
or `off`. Existing firmware keeps its original Autoplay property.
