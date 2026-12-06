# AirPlay 2 on Sonos S1 and Home Assistant speakers

Enable **AirPlay 2** per speaker on the Web UI **Speakers** page to advertise an AirPlay 2 receiver on your home network for each chosen speaker—both Sonos S1 rooms and non-Sonos Home Assistant media players.

## How it works

1. Each enabled speaker gets an isolated `shairport-sync` AirPlay 2 receiver instance (unique TCP/UDP ports, `airplay_device_id_offset`, metadata FIFO, and D-Bus nametag) sharing the Pi's `nqptp` timing daemon.
2. `shairport-sync` outputs unattenuated 44.1 kHz / 16-bit stereo PCM (`ignore_volume_control = "yes"`) so audio stays bit-perfect.
3. The bridge wraps live PCM in a streaming RIFF/WAV header directly in Python (`tools/cast_stream.py`)—zero transcode overhead and near-instant playback latency on Sonos S1—and sends that LAN URL to the speaker's group coordinator (or an optional FFmpeg MP3 320 kbps fallback for Home Assistant speakers that do not accept live WAV).
4. On Sonos S1, targeting the room's **group coordinator** preserves Sonos multi-room synchronization across the existing group without clearing `Q:0`.
5. While AirPlay is active, the bridge pushes real-time track title, artist, album, and cover art to both the Sonos S1 speaker (so the Sonos app displays the current song and artwork) and the CR100 virtual ZonePlayer (including track duration/progress from `astm`/`prgr` and remote transport controls `Play`, `Pause`, `Stop`, `Next`, `Previous`), forwarding CR100 button presses back to the iPhone/Mac over D-Bus (`org.gnome.ShairportSync.RemoteControl`).
6. Volume syncs in both directions between the AirPlay sender and the speaker (with echo suppression and an optional maximum volume cap). Pausing AirPlay keeps the session and track visible on the CR100 so playback can be resumed from either the CR100 or the AirPlay client. When the AirPlay client disconnects or you stop casting, the speaker automatically restores its previous media source, queue track/position, and playback state (playing, paused, or stopped) while keeping the current volume level. Starting another source on the CR100, Sonos S1 app, or an alarm cleanly ends the AirPlay session and drops the AirPlay client without overriding the new selection.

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

## Limits

- **Queue (`Q:0`):** AirPlay is a live push stream; the iPhone/Mac does not expose its Up Next list. Your speaker's existing Sonos queue is left untouched, and picking a queued track on the CR100 hands control back to `Q:0`.
- **Seeking from CR100:** Track duration, elapsed progress, and the CR100 progress/seek bar are displayed using AirPlay `astm`/`prgr` timing and follow scrubs made on the sender, though AirPlay 2 receivers cannot jump an iOS/macOS app to an arbitrary timestamp so timestamp `Seek` requests from the CR100 are rejected cleanly.
- **Non-Sonos Home Assistant speakers:** Most speakers play the default lossless WAV stream cleanly; if a specific speaker rejects unbounded WAV, switch the AirPlay stream format to **MP3 320 kbps** (or set `"airplay_format": "mp3"` on that room).
