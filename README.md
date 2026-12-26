# CR100 Bridge

![Sonos CR100 showing Sonos and third-party speakers on its Rooms screen](assets/hero.jpg)

Use a Sonos CR100 to control Sonos S1 or S2 speakers directly, or control Sonos and supported third-party speakers through Home Assistant. A Raspberry Pi gives the CR100 a SonosNet connection and presents your selected speakers as rooms on the controller. Paired with custom firmware, it can also control other smart home devices like lights and thermostats.

The bridge also lets you stream from an iPhone, iPad, or Mac to older Sonos speakers without built-in AirPlay. In **Speakers**, turn on [AirPlay 2](docs/features/AIRPLAY.md) for a room shown on the CR100 and select **Save changes**.

```mermaid
flowchart LR
    CR100["Sonos CR100"] ---|SonosNet on built-in Wi-Fi| Pi["Raspberry Pi"]
    Pi ---|Ethernet or second adapter| LAN["Home network"]
    LAN --- Sonos["Sonos speakers"]
    LAN --- HA["Home Assistant"]
    HA --- Speakers["Supported media players"]
```

## Supported installation

- Sonos CR100 controller.
- Raspberry Pi 4 Model B or Raspberry Pi 3 Model B+ running **64-bit Kali Linux** with systemd and Python 3.11 or newer.
- Ethernet or a second network adapter for your home network and internet access, plus `sudo` access on the Pi.
- Sonos speakers on your home network, or a reachable Home Assistant instance with the media players you want to control. Home Assistant setup requires a long-lived access token.

> [!IMPORTANT]
> The Pi’s built-in Wi-Fi (`wlan0`) is dedicated to the CR100. Connect to the Pi over Ethernet or a second adapter before running the installer, including when using SSH. The controller network uses `192.168.69.0/24`, so your home network must use a different, non-overlapping subnet.

## Install

On the Pi, clone the repository and run the installer:

```sh
git clone https://github.com/DanielDavis05/Cr100-Bridge.git
cd Cr100-Bridge
./install.sh --check
sudo ./install.sh
```

The first command with `install.sh` checks the Pi and its network setup. The second installs the bridge services and patches the Pi’s Wi-Fi firmware. Reboot the Pi if the installer reports that it needs to load the new firmware. Open the URL printed by the installer, typically `http://<pi-address>:8080`, from a device on your home network.

## Pair and play

1. Set a password for the web interface.
2. Open **Speaker source** and choose **Sonos** or **Home Assistant**. For Home Assistant, enter its URL and long-lived access token.
3. Open **Speakers**, turn on **Show on CR100** for the rooms you want, and select **Save changes**.
4. On a factory-reset CR100, press **OK** through the welcome screens until you see **Connect to a Sonos Component**. Leave the controller on this screen.

   ![CR100 emulator showing Connect to a Sonos Component with arrows pointing to Mute and Vol+](assets/cr100-pairing.png)

5. In the web interface, open **Controllers** and select **Pair controller**. This takes the place of pressing **Mute** and **Vol+** on a speaker. The bridge waits up to three minutes. For additional CR100s, select **Add controller**.

   ![Controllers page with the Pair controller button above Pairing settings](assets/pair-controller.png)

6. When the CR100 confirms the connection, press **OK**. Open **Rooms**, select a speaker, and try playing something. If the room is missing or the controller keeps searching, start with the [health checks](docs/guides/health-checks.md).

Each CR100 shows all available rooms by default. To choose a room list for one CR100, open **Controllers**, find its **Rooms shown** row, and select **Choose rooms**.

## Music services

### Services linked in the Sonos app

Open **Music Services** and check the speaker under **Sonos household source**. If it belongs to the wrong household, enter the IP address of a speaker in the right one. Enable **Forward Sonos music services to the CR100**, choose the services to show in the **Music** menu, and select **Save changes**.

![Music Services with Plex selected, Sonos Radio unchecked, and a link to Spotify settings](assets/music-services.png)

Forwarded services other than Spotify require a Sonos room. If discovery fails, the bridge retries five times over about nine minutes and reloads the players when discovery succeeds.

If you can browse Plex or another local service but covers are missing, see [Artwork from a local server](docs/guides/troubleshooting.md#artwork-from-a-local-server).

### Spotify

Spotify has its own settings and can work independently of the forwarding switch. To use the account linked in the Sonos app, open **Spotify**, choose **Sonos-managed**, enable **Show Spotify on the controller**, and select **Save changes**.

<details>
<summary>Show the Sonos-managed Spotify settings</summary>

![Spotify settings with Sonos-managed selected and Show Spotify on the controller enabled](assets/spotify.png)

</details>

For non-Sonos rooms, first select **Bridge-managed** and complete both **Sign in to Spotify** and **Connect playback** with the same account. See [queue playback, repeat and Spotify Autoplay](docs/features/QUEUE-PLAYBACK.md) for play modes and speaker-specific behavior.

## Controller firmware

This will be released separately.

## Help and further setup

- [Dev update notes for December 26, 2026](docs/releases/2026-12-26-dev.md) cover playback, alarms, settings and update recovery.
- [Health checks](docs/guides/health-checks.md) and [troubleshooting](docs/guides/troubleshooting.md) for pairing, radio, and speaker issues.
- [Deploying, updating, and rolling back](docs/guides/deploying.md) for the bridge software on the Pi.
- [Radio](docs/features/RADIO.md), [third-party speaker playback](docs/features/NON-SONOS-PLAYBACK.md), and [Home Assistant device controls](docs/features/SMART-DEVICES.md) for optional features.
- [Feature documentation](docs/features/) and [research notes](docs/research/) for implementation details and testing records.

## Contributing

Contributions are welcome! Start from `dev` and select `dev` as the base branch for your pull request.
