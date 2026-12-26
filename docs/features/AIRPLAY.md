# AirPlay 2 on Sonos S1 and Home Assistant speakers

Enable **AirPlay 2** per speaker on the Web UI **Speakers** page to advertise an AirPlay 2 receiver on your home network for each chosen speaker—both Sonos S1 rooms and non-Sonos Home Assistant media players.

## How it works

1. Each enabled speaker gets an isolated `shairport-sync` AirPlay 2 receiver instance (unique TCP/UDP ports, `airplay_device_id_offset`, metadata FIFO, and D-Bus nametag) sharing the Pi's `nqptp` timing daemon.
2. `shairport-sync` outputs unattenuated 44.1 kHz / 16-bit stereo PCM (`ignore_volume_control = "yes"`) so audio stays bit-perfect.
3. The bridge wraps live PCM in a streaming RIFF/WAV header directly in Python (`tools/cast_stream.py`)—zero transcode overhead and near-instant playback latency on Sonos S1—and sends that LAN URL to the speaker's group coordinator (or an optional FFmpeg MP3 320 kbps fallback for Home Assistant speakers that do not accept live WAV).
4. On Sonos S1, targeting the room's **group coordinator** preserves Sonos multi-room synchronization across the existing group without clearing `Q:0`.
5. While AirPlay is active, the bridge pushes real-time track title, artist, album, and cover art to both the Sonos S1 speaker (so the Sonos app displays the current song and artwork) and the CR100 virtual ZonePlayer (with remote transport controls `Play`, `Pause`, `Stop`, `Next`, `Previous`), forwarding CR100 button presses back to the iPhone/Mac over D-Bus (`org.gnome.ShairportSync.RemoteControl`).
6. Volume syncs in both directions with echo suppression. The optional `max_volume` setting limits each speaker when AirPlay changes the volume.

## Pausing, switching and disconnecting

Pause keeps the AirPlay session and track visible on the CR100. Resume from the CR100 or the sender. After a long pause or a move to a different group, the bridge checks which stream the destination has selected before restarting it. If the speaker cannot confirm the stream, try Play again when it is reachable. Choosing a different source on the CR100, the speaker, or an alarm ends casting and leaves that choice in place. An earlier radio lookup cannot reclaim the room after AirPlay takes over.

When another sender interrupts the session, the bridge clears the previous sender’s name, track details and artwork. The original speaker selection is still saved for when casting ends.

Disconnect the sender or press Stop on the CR100 to return to the previous source at the current volume. Previously playing media resumes automatically. Paused and stopped selections stay silent until you press Play.

If AirPlay interrupts a ringing alarm, disconnecting leaves the speaker silent. The bridge never restarts the alarm’s station or chime. If a new alarm starts or you select another source while the bridge is restoring playback, the bridge stops sending restore commands.

- **Sonos S1** restores the selected source, queue track, play mode and position where the source supports seeking. The speaker may show a reselected paused track as stopped.
- **Radio and bridge queues** retain the station, episode or queue selection. Play reacquires the stream and uses the saved position for a seekable episode or paused queue track.
- **Other Home Assistant players** may only load a media ID by starting playback. The bridge keeps a paused or stopped selection in memory and shows it on the CR100. Press Play on the CR100 to reload the original media ID and seek if supported. This requires the player to have reported an ID that is still playable. A new selection or a bridge restart discards this saved state.

## Setup on existing Pis

Fresh runs of `sudo ./install.sh` build and configure `nqptp`, `shairport-sync` (`--with-airplay-2`), Avahi interface isolation (`deny-interfaces=sonos0,wlan0,mon0`), and the multi-instance D-Bus policy automatically.

If your Pi was installed earlier and updated via the `dev` channel, run the standalone setup helper once:

```sh
sudo cr100-bridge install-airplay2
sudo cr100-bridge restart
```

Check readiness without making changes:

```sh
sudo cr100-bridge install-airplay2 --check
```

## Configuration

Per-speaker fields inside `rooms[]` in `bridge-config.json`:

- `airplay`: `true` to advertise an AirPlay 2 receiver for this room.
- `airplay_name`: optional AirPlay display name (defaults to the room's name).
- `airplay_format`: optional per-room override (`"wav"` or `"mp3"`).

Global `airplay` section:

```json
"airplay": {
  "enabled": true,
  "format": "wav",
  "stream_port": 8405,
  "stream_host": null,
  "base_port": 7000,
  "udp_base": 6001,
  "interface": null,
  "dbus_bus": "system",
  "volume_sync": true,
  "max_volume": 100
}
```

`max_volume` ranges from 1 to 100. With volume sync enabled, a group volume change applies the same adjustment to each member, then limits each result individually. For example, with a limit of 40, increasing a group from an average of 20 to 40 changes levels of 10 and 30 to 30 and 40. The resulting average can be below the requested level. This setting applies only to volume changes from AirPlay. The CR100 and physical volume controls retain their normal range.

## Limits

- **Queue (`Q:0`):** AirPlay is a live push stream; the iPhone/Mac does not expose its Up Next list. Your speaker's existing Sonos queue is left untouched, and picking a queued track on the CR100 hands control back to `Q:0`.
- **Progress & seeking from CR100:** AirPlay 2 buffered audio does not provide a reliable live playback position clock or arbitrary-timestamp seek to receivers, so track duration/progress (`NOT_IMPLEMENTED`) and `Seek` are intentionally omitted on the CR100 during AirPlay rather than showing an inaccurate progress bar.
- **Non-Sonos Home Assistant speakers:** Most speakers play the default lossless WAV stream cleanly; if a specific speaker rejects unbounded WAV, switch the AirPlay stream format to **MP3 320 kbps** (or set `"airplay_format": "mp3"` on that room).
