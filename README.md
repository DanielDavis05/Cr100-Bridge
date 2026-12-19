# CR100 Bridge

![Sonos CR100 showing Sonos and third-party speakers on its Rooms screen](assets/hero.jpg)

Use a Sonos CR100 to control Sonos S1 or S2 speakers directly, or control Sonos and supported third-party speakers through Home Assistant. A Raspberry Pi gives the CR100 a SonosNet connection and presents your selected speakers as rooms on the controller. Paired with custom firmware, it can also control other smart home devices like lights and thermostats.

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
3. Open **Speakers** and mark the rooms you want to make available to your CR100s.
4. Open **Controllers** and select **Pair controller**, then put the CR100 into add-to-household setup mode. The pairing window lasts up to three minutes. Use **Add controller** for any additional CR100s.

   ![Pairing section of the Controllers page with the blue Pair controller button on the bottom right](assets/pair-controller.png)

5. On the CR100, open **Rooms**, select a speaker, and try playing something. If the room is missing or the controller keeps searching, start with the [health checks](docs/guides/health-checks.md).

Each CR100 shows all available rooms by default. To choose a room list for one CR100, open **Controllers**, find its **Rooms shown** row, and select **Choose rooms**.

## Music services

Open **Music Services** to forward accounts already linked in the Sonos app. Choose the services to show and save. If automatic discovery selects the wrong household, enter a speaker IP. After a discovery failure the bridge retries five times over about nine minutes and reloads the players when discovery recovers.

Choose **Spotify → Sonos-managed** and enable **Show Spotify on the controller** to use your Sonos Spotify account independently of the other services. For non-Sonos rooms, complete both bridge Spotify sign-ins in **Bridge-managed** mode first. Other forwarded services require a Sonos room.

See [queue playback, repeat and Spotify Autoplay](docs/features/QUEUE-PLAYBACK.md) for play modes and speaker-specific behavior.

Artwork from private addresses is blocked by default. For a trusted local artwork server, add its exact scheme, IP address and port to `sonos_smapi.trusted_art_origins` in the bridge configuration, for example `["http://192.168.1.20:32400"]`. Only add servers you trust to receive artwork requests.

## Controller firmware

This will be released separately.

## Help and further setup

- [Health checks](docs/guides/health-checks.md) and [troubleshooting](docs/guides/troubleshooting.md) for pairing, radio, and speaker issues.
- [Deploying, updating, and rolling back](docs/guides/deploying.md) for the bridge software on the Pi.
- [Radio](docs/features/RADIO.md), [third-party speaker playback](docs/features/NON-SONOS-PLAYBACK.md), and [Home Assistant device controls](docs/features/SMART-DEVICES.md) for optional features.
- [Feature documentation](docs/features/) and [research notes](docs/research/) for implementation details and testing records.
