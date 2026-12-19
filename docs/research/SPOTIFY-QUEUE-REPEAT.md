# Spotify queue, repeat and Autoplay

This is the pre-change investigation. See [queue playback](../features/QUEUE-PLAYBACK.md)
for the implemented behavior and controller build.

Investigation of bridge revision `597210c`, 19 December 2026. The tests used the
virtual player's HTTP interface, a loopback Sonos coordinator, a simulated
Home Assistant WebSocket server and simulated Spotify responses. They establish
what the bridge sends and how it responds to speaker state. The physical
controller and speaker still need a trace to
attribute a particular restart.

## Why playback can return to the first song

The CR100 Play Mode menu combines two independent settings. **Repeat** in
the 4.3.2 controller family repeats the queue (`REPEAT_ALL`). **Shuffle-Repeat**
is `SHUFFLE`. A one-song queue makes Repeat sound like Repeat One. Adding a
second song reveals the difference. The R29 controller UI and native player
strings contain the four legacy modes and no `REPEAT_ONE`. Its Spotify menu
extension delegates the stock choices and adds a separate Autoplay toggle.
A different controller build needs its own check.

[Spotify Autoplay](../../tools/ui_events.py#L454) saves a household preference.
It sends no play-mode change to the room. Starting a new Sonos queue also
doesn't explicitly reset the mode. With repeat still active the speaker can
wrap directly to the first track. The bridge keeps following the queue when
the speaker is playing, so it never sees exhaustion. The infinity icon can
still say Autoplay is armed.

For recommendations after one pass, use **Normal** or **Shuffle** with
**Spotify Autoplay On**. For a single song on repeat with this controller,
use **Repeat** on a one-row Sonos queue. A direct Connect track has different
controls, as shown below.

### Sonos through Home Assistant

In [Developer Tools → States](https://www.home-assistant.io/docs/tools/dev-tools/),
inspect the Sonos coordinator's `media_player` entity during the last song.
Read `repeat`, `shuffle`, `queue_position`, `queue_size` and `media_position`
where available. Repeat the read when the first song returns. Changing the
state in Developer Tools would invalidate this check.

| CR100 choice | HA repeat | HA shuffle | Expected queue behavior |
| --- | --- | --- | --- |
| Normal | off | false | Play once in order |
| Shuffle | off | true | Play once in shuffled order |
| Repeat | all | false | Loop the queue |
| Shuffle-Repeat | all | true | Loop the shuffled queue |
| Repeat One from a capable client | one | either | Loop the current occurrence |

The [HA backend](../../tools/ha_backend.py#L521) sends both `shuffle_set`
and `repeat_set` when supported, even if just one changed. In the
[upstream Sonos integration](https://github.com/home-assistant/core/blob/dev/homeassistant/components/sonos/media_player.py#L322-L339)
each setter reconstructs a combined Sonos play mode using the other value
from [cached speaker state](https://github.com/home-assistant/core/blob/dev/homeassistant/components/sonos/media.py#L130-L136).
If the first change has yet to arrive, the second can restore the previous
shuffle setting. This possible race concerns shuffle. The installed HA
version was unavailable.

For a verified HA Sonos binding, [the policy](../../tools/spotify_autoplay.py#L50)
reads transport, track and media directly from the Sonos coordinator. Its
snapshot omits GetTransportSettings. The HA mode can therefore be visible
on the controller yet absent from the completion decision. In a simulated
direct Connect single, HA reported Repeat All and the policy still dispatched
a recommendation after the song ended. A successful HA mode write alone
doesn't confirm that a finite Connect song will repeat.

If HA says `off` and audio loops, compare the physical coordinator's
GetTransportSettings with HA and record GetMediaInfo, GetPositionInfo and
GetTransportInfo across the transition. Check the bridge log for
`spotify-autoplay-next` and compare with HA calls to `sonos.play_queue`
or `media_player.play_media`. A bridge recommendation request alone
doesn't prove which audio the receiver played.

The [HA regression test](../../tools/test_spotify_bridge.py#L124) drives
both outcomes without touching a real speaker. Run it from the project root.

```sh
python -m pytest -q tools/test_spotify_bridge.py -k repeat_wrap
```

### Distinguishing a rewind from a restart

In a two-song queue at 99 of 100 seconds on its final song, the first two
observations below produced the same results with repeat off, one or all.

| Coordinator reports | Bridge response |
| --- | --- |
| Row 1, stopped at zero twice | Counts both rows as history and starts one Connect recommendation. No queue seek or play. |
| Row 1, playing at zero and then one second | Follows row 1 and moves its cursor back to zero. No queue seek, play or recommendation. |
| Same row, still playing, position returns to zero | Resets its end-of-track progress and keeps following the song. |
| Last row finishes, a new song is appended after the last playing sample | Plays the new row ahead of recommendations. |

A return to row 1 on the display is normal for a stopped Sonos queue. Audible
playback with increasing position is the useful distinction. I could not
reproduce the bridge issuing a queue restart after a clean, unchanged queue
ended. If the mode is Normal and the first song really plays again, capture
the source and position before attributing the restart to repeat. A switch to
`x-sonos-vli` means Connect took over. A continued `x-rincon-queue` means the
speaker is playing the explicit queue.

## What owns each operation today

| Selection or route | Queue and playback | Repeat and Autoplay |
| --- | --- | --- |
| CR100 Clear/Add/Seek/Play, including a single song | Sonos owns Q:0. The policy can adopt a playing Spotify row after transition. | Sonos applies the mode. The bridge watches for exhaustion. |
| Direct Spotify track via SetAVTransportURI, bridge Autoplay on | Clears Q:0 and starts a finite one-track Connect session. Recommendations use the same route. | Both repeat flags forced off. Direct Sonos rejects subsequent repeat commands. |
| Same direct track with Autoplay off | One explicit Sonos row | Native queue modes. No related music. |
| Album, playlist or Play from here | Native Sonos queue. Play from here uses the selected occurrence and remaining rows on direct Sonos. | Native modes. If eligible, related tracks start outside Q:0 after completion. |
| Mixed queue with library tracks or queued radio episodes | Explicit rows keep their order. A non-Spotify row observed playing disarms further recommendations for that run. | Native repeat still applies. Starting or resuming observation later on a Spotify row can miss that boundary. |
| Sonos-managed Spotify catalogue | Forwarded service uses the native playback plan. | The bridge Spotify continuation policy is absent in this configuration. |
| Spotify app on Sonos | A verified Connect account can supply Up Next. Only explicitly added upcoming rows are editable. | The bridge leaves progression with Spotify. Up Next supplies no repeat handler. |
| Sonos via Home Assistant | Native Sonos can still host the continuation policy. HA reports and writes modes according to its feature flags. | HA mode availability can differ from direct Sonos. |
| Non-Sonos Connect | Bridge sends a fixed list to the receiver. Spotify advances it. | The bridge sends repeat flags and uses a track context for Autoplay. An add during recommendations updates the local list without sending it to the receiver. |
| Non-Sonos URL relay | Bridge advances its own list on audio completion. | Repeat One replays the current row. Next skips it. Repeat All wraps. No Spotify continuation. |
| Live radio, line-in or a cast | Separate active source with saved queue state | Keep these outside queue exhaustion logic. |

The actual AVTransport sequence matters more than the label **Play Now**.
See [provider routing](../../tools/zoneplayers.py#L365),
[collection actions](../../tools/spotify_ui_actions.py#L302),
[route selection](../../tools/bridge_runtime.py#L35) and
[Connect Up Next](../../tools/spotify_up_next.py#L44).

## Confirmed inconsistencies

* **Capabilities and commands disagree across sources.** The
  [service description](../../tools/zp80/fixtures/xml/AVTransport1.xml#L62)
  lists four modes. Live native queue events list six. With Autoplay on, a
  queued Repeat One request survived the HTTP write, GetTransportSettings
  and LastChange. On a direct Connect single, recommendation or external
  Connect source, Repeat One and Repeat All returned UPnP 501. The
  [Sonos capability check](../../tools/sonos_backend.py#L616) rejects them
  before a policy can handle them. [Finite Connect starts](../../tools/spotify_connect.py#L537)
  also clear both flags.
* **Next and completion use different rules.** [Next](../../tools/spotify_autoplay.py#L348)
  checks normal, unshuffled mode before recommending at the visible tail.
  [Automatic completion](../../tools/spotify_autoplay.py#L645) checks progress
  and terminal observations but ignores repeat. It can launch a recommendation
  during a terminal pause or stop under repeat. This defect produces a switch
  to Connect. It doesn't issue a command to replay Q:0. The icon and Next capability claim
  can also remain active when a recommendation cannot run.
* **History depends on observation.** A mixed queue ending on Spotify
  continued if only its last row was observed, and stopped if the library
  row was also observed. Recommendation deduplication knows observed tracks
  and can miss earlier rows after a late start. Identical explicit songs
  must retain their separate positions.
* **Large queues incur a full browse per poll.** At 1, 2, 120 and 1,000 rows,
  three playing ticks generated three full queue reads in each case. The
  [reader](../../tools/spotify_autoplay.py#L71) rejects partial pages.
* **Bridge queue shuffle can skip rows.** With shuffle already on,
  [replace](../../tools/bridge_queue.py#L112) builds the permutation before
  setting the cursor. Five entries with `random.Random(1)` produced playback
  order 3, 4, 5, 1, 2 starting at 1, so the relay played only 1 and 2.

## Recommended changes, in order

1. **Let the speaker own every explicit Sonos selection.** Put one selected
   song in Q:0 just like a one-song playlist. Keep Play from here explicit.
   This changes the direct Autoplay-on single from zero visible rows to one.
   Keep recommendations outside the queue and retain the existing
   [preference and queue priority rules](../features/SPOTIFY-CONNECT.md#L232).
   Validate the native Spotify playback route before replacing a working
   queue. Test rooms with bridge credentials but no linked Sonos Spotify
   account before retiring the finite Connect fallback.
2. **Use one decision for the icon, Next, and natural completion.** For
   HA Sonos, read the verified coordinator's actual mode at the boundary.
   Change only the requested dimensions in HA and confirm the combined
   readback before relying on it. Keep
   the household preference separate from the effective per-room mode.
   Repeat One holds the current occurrence on natural completion. Manual
   Next may skip it. Repeat All wraps the explicit queue. Both suppress
   recommendations without changing the saved preference. With repeat off,
   drain explicit rows first, then recommend only on a verified, eligible
   Spotify finish. Under shuffle, a visible last row does not prove exhaustion.
   Never infer completion from a pause, stop command, source change, group
   change, sleep timer or an unconfirmed mode. Recheck before dispatch.
3. **Expose Repeat Track separately on the controller.** Preserve the
   existing Repeat Queue choice. A legacy menu needs a distinct action and
   readback for Repeat Track even if SOAP accepts it. For a bridge-owned
   recommendation, offer track repeat only after implementing it for that
   session. Keep the Spotify app in control of unrelated sessions.
4. **Separate played history from new additions.** Track the queue revision
   and row occurrence, refresh on edits and recheck at handoff. Cache and
   page large queues. Define mixed-source eligibility over the selected
   sequence so a missed poll cannot change the outcome. Avoid replaying a
   retained prefix on rewind. Give queued additions during non-Sonos Connect
   recommendations a verified handoff and fix shuffle initialization before
   selecting the first row.

### Acceptance checks

For one song, two different songs, duplicates, an album or playlist, a
shuffled list and a Spotify/library/Spotify mix, test repeat off, one and all
with Autoplay on and off. Check natural completion separately from Next,
pause, Stop, changing modes during the final seconds, and adding a row during
a recommendation. Compare the controller's selected mode, the coordinator's
GetTransportSettings, the active source, row, position and actual audio.
An Autoplay toggle should never restart audio or change the Spotify account.
