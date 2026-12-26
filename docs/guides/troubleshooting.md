# Bridge troubleshooting

Symptoms seen on real hardware, what caused them, and what to do. Run the
[health checks](health-checks.md) first; they tell you which layer is broken.

```sh
PI=kali@<pi-address>
CR=192.168.69.52
```

Useful logs:

```sh
ssh $PI 'sudo journalctl -u cr100-bridge -u cr100-radio -u cr100-webui --since "1 hour ago" --no-pager -o short-iso | tail -100'
ssh $PI 'sudo cr100-bridge logs'      # follow all bridge services live
```

## Controller shows "Searching for Sonos components"

If this happens only on a quick wake, check the events for that controller in
`/run/cr100-bridge/link.jsonl`. Deep standby resets the CR100's Wi-Fi association.
The bridge looks for the controller cancelling both room and topology events,
then checks for a power-save reply. After several unanswered beacons it sends
early probe responses (`standby-probing`). A rapid association request logs
`standby-rejoined`. A poll from a controller still on the network stops the
probes and leaves normal buffering in place.

After a longer sleep, `cr100-searching` followed by `link-heard` is expected.
These events describe the bridge's radio state. They don't tell you which
screen the controller displayed. If the CR100 skips an unsubscribe, the bridge
can still take up to about seven seconds of silence to start probing.

If the radio stays associated, check the controller's application log for
`associated ZP missing from ZGT event`. The CR100 can discard the current
room when a topology event reports a different boot sequence for its player,
even if the room UUID is unchanged. Refreshing About information should leave
that sequence alone. A virtual player restart or a compatibility update can
still change it.

```sh
curl --interface 192.168.69.1 -m 5 "http://$CR:3400/status/opt/log/anacapa.trace" | grep -E 'ZGT|re-association' | tail -20
sudo journalctl -u cr100-bridge --since '2 hours ago' -o short-iso | grep -E 'ha-(dis)?connected|ZoneGroupTopology|standby-|link-heard' | tail -40
```

Run both commands on the Pi with `CR` set to the controller's IP. Its clock
may differ from the Pi's, so compare the order of events.

Work down this list. Each item rules out a layer.

1. **Is the radio alive?** Check the Nexmon firmware (below). A crashed firmware
   leaves `cr100-bridge` "active" with no working radio.
2. **Is the controller associated and exchanging traffic?** Look at
   `/run/cr100-bridge/link.jsonl` and `ping $CR` from the Pi. If it isn't
   associated, wake it: a sleeping CR100 doesn't search on its own after a bridge
   restart.
3. **Associated, but discovery fails?** Run
   `curl --interface 192.168.69.1 -m 5 http://$CR:3400/status/uptime` from the Pi.
   If that times out while radio traffic flows, look at transmit-queue
   interference:
   - **A paired controller that is switched off.** The bridge keeps sending
     reconnect probes to it, and on unpatched firmware those probes delayed beacons
     and knocked the working controller off. The installed Nexmon patch sends
     probes without ACK retries and stamps beacons in hardware, which fixed this in
     testing. If it comes back, run
     `sudo cr100-bridge controller-search <mac> pause` for the absent controller.
     Pausing keeps the pairing and applies without a radio restart. Run
     `controller-search <mac> resume` before using that controller again.
   - **Firmware power saving.** The radio service turns the firmware's MPC
     setting off at startup and after every firmware reload, separately from
     Linux `power_save`. `status.py` and the radio service log show whether it is
     verified.
4. **Link fine, but no rooms?** If Rooms shows only **CR100 Bridge**, no allowed
   speaker is reachable. See "Speaker shown as unavailable" below, and check
   **Speakers** for rooms available to the bridge and **Rooms shown** on the
   **Controllers** page for that CR100's room list.

   After a Home Assistant room has worked, the bridge waits two minutes
   through a loss of availability before counting that room as missing for
   diagnostic display. Controls still report the outage immediately. A room
   that returns counts as reachable right away. An empty setup or a controller
   with no reachable rooms at startup can show the diagnostic entry immediately.

Avoid rebooting the controller over and over to "fix" this. A reboot can clear
it, but it also erases the state you need to measure. Capture `link.jsonl`,
`/status/dmesg` and `/status/getassoc` first.

## Nexmon firmware crashes

Signs: `dmesg` on the Pi shows `Firmware has halted or crashed`, `wlan0`/`mon0`
disappear, and the journal shows "Network is down". One boot recorded hundreds
of crashes.

- Each crash leaves a dump in `/sys/class/devcoredump`.
- Recover with `sudo systemctl restart cr100-radio cr100-bridge`, or reboot the
  Pi if the interfaces don't come back.
- Earlier crash causes were bursts of unacknowledged unicast frames (four or
  more back to back crashed the firmware) and a use-after-free while receiving.
  The link paces transmissions to avoid the first. If crashes come back after a
  change, suspect new burst traffic first.
- Burst-injection tools (for example `aireplay-ng -9`) crash the firmware and
  renumber the phy. Don't run them on the bridge radio.

## Speaker shown as unavailable when it isn't

A speaker that answers slowly can look unavailable. An S1 ZP80 sometimes takes
about 5 s to answer `GetPositionInfo`. With the old 3 s timeout the bridge
dropped the room, reloaded the players and left controllers searching. The
read timeout is now 8 s (`sonos_backend.READ_TIMEOUT`).

Check from the Pi:

```sh
ssh $PI 'curl -sS -m 10 -o /dev/null -w "%{http_code} %{time_total}s\n" http://<speaker-ip>:1400/xml/device_description.xml'
ssh $PI 'sudo journalctl -u cr100-bridge --since "30 min ago" -o cat | grep -iE "unavailable|timeout|reload" | tail'
```

Other Sonos-backend quirks:

- GENA events from old players arrive 2–8 s late and merged, so the backend
  re-reads state after each action. A short delay after a button press is normal.
- Transport actions must go to the group coordinator: a group member reports
  PLAYING even when it isn't in charge.
- Radio streams have no Pause; the backend sends Stop.

## Web UI is slow

The Pi is rarely the bottleneck. Speaker pages wait synchronously for discovery
and status reads, and they share one lock, so one slow speaker slows every page.
Check `uptime` and the speaker response times before suspecting load.

## New controller menus don't appear

- Menus a CR100 has already loaded can stay cached until its next discovery
  refresh. Leave it awake for a minute or reboot it once.
- Room Settings, Bridge Diagnostics, Spotify track actions and the Autoplay mode
  need the custom controller firmware. A stock controller keeps the older
  **Music > Speaker Settings** workaround, which is off by default.
- Check that the speaker is available under **Speakers** and that the CR100's
  **Rooms shown** selection includes the room.

## Forwarded Sonos services are missing from Music

Check that forwarding is enabled and the Sonos app shows an active account.
Look for `sonos-smapi-registered` in the bridge log. The CR100 uses a 16-bit
service type, calculated as the advertised ID times 256 plus 7. Earlier dev
builds assigned IDs above 255. Update the bridge if the logged `virtual_id`
exceeds 255 and let the controller discover the updated service list. The
upstream ID can still exceed 255. Playback uses the original Sonos account.

If a speaker returns an empty account list at startup, the bridge checks that
same speaker up to five more times and reloads when accounts appear. Look for
`sonos-smapi-empty-accounts` and `sonos-smapi-accounts-recovered`.

## Artwork from a local server

The bridge can fetch covers from Plex and other servers on private IPv4 and
unique local IPv6 networks automatically. You can remove the old
`sonos_smapi.trusted_art_origins` setting. It no longer limits requests.
Only forward services you trust, since their artwork URLs and redirects
can direct the Pi to other devices on your network.

If you can browse a service but covers are missing, check that the Pi can
resolve the server’s hostname and reach its HTTP or HTTPS port. Use the
server’s LAN address. The bridge still rejects loopback and link-local
addresses, including on redirects. The URL must return an image up to 4 MiB
and 16 megapixels.

## A controller firmware update fails

See the CFW project's [shipping guide](../../../cr100-firmware/docs/guides/shipping-a-release.md#if-it-fails).
In short: read `/status/jffs/upgrade.log` on the controller and the update record
on the Controllers page. A connection error before any download happened once
when updating from a release with an old TLS retry bug; retrying from the newer
release fixed it.

## Pairing

- Pairing happens on channel 1, then the controller moves to the bridge channel.
  On a factory-reset CR100, press **OK** until **Connect to a Sonos Component**
  shows the **Mute** and **Vol+** buttons. Then run `sudo cr100-bridge pair`
  on the Pi. It waits up to three minutes.
- With a controller already paired, the running link does the pairing
  (`tools/link_pairing.py`), so other controllers stay connected. On channel 6 or
  11 it visits channel 1 for about 30 ms of each 102 ms beacon interval. The link
  log shows `pairing-started`, `controller-added` and `pairing-ended`, and
  `/run/cr100-bridge/pair-status.json` holds the latest result.
- If the running link doesn't answer within 20 s, the command pauses the bridge
  and pairs the old way. A failed attempt keeps the previous pairing and restarts
  the bridge.
- **Changing the channel** (Controllers → Radio channel) restarts the radio link.
  Each paired CR100 loses the bridge, scans channels 1, 6 and 11, and reconnects
  on the new one. A sleeping controller reconnects when you wake it.
- Keep `/var/lib/cr100-bridge/bridge-state.radio-pn.json` with the pairing state.
  Losing it causes nonce reuse and replay drops. If it's corrupt, the radio
  refuses to start rather than encrypt with a reused counter.

## Developer gotchas

- Injected frames need a radiotap header of length 8. Length 0 is silently dropped.
- Beacons must stay on the TSF grid, or a dozing CR100 misses them and declares
  the AP lost after 2 s.
- The CR100 driver attempts discovery on wake, but the Pi may see only the
  association request. The first channel scan lasts about 100 ms. The bridge
  sends unicast probe responses during acquisition because beacons alone
  cannot select an access point. A discovery request alone doesn't confirm
  that the controller received a reply.
- After `webui.py` reloads, its command line is just `python3`. Find it with
  `ss -ltnp | grep :8080`, not `pgrep`.
- Monitor-mode captures on the Pi include locally echoed injected frames. Their
  timestamps don't show when a frame actually went on air.
