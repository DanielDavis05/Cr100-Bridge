# Cr100-Bridge End-to-End Testing Suite

Comprehensive end-to-end test suite exercising the real `Cr100-Bridge` software across:

1. **Real SH4 Hardware Emulators (`@pytest.mark.emulator`)**
   - **Emulated CR100 (RE100 R29 custom firmware & Stock 4.3)** running unmodified SH4 firmware (`hh.anacapad` + Flash UI) on a disposable `qcow2` overlay connected over an isolated Linux L2 bridge (`br-cr100-e2e`, `192.168.69.0/24`) with zero host LAN leakage.
   - **Latest ZP80 Emulator (`ZP80-7.1`, Sonos S1 `57.23`)** running unmodified SH4 firmware + M16 MCU peripheral model + DSP on a disposable NAND copy connected over a second isolated Linux L2 bridge (`br-lan-e2e`, `192.168.77.0/24`).
   - **Real `Cr100-Bridge`** (`zoneplayers.py`, `webui.py`, `dnsmasq` DNS spoof) bridging the two virtual Ethernet segments just like a Raspberry Pi (`wlan0` <-> `eth0`).
   - Verified via live UPnP/SOAP/GENA/SSDP wire traffic, real HTTP audio stream fetches by the ZP80, real UDP 3481 (`RCV1` HMAC-SHA256) remote control, and real CR100 320x240 RGB565 framebuffer captures + Tesseract OCR.

2. **Full-Stack Live-Process, Browser & Real-Binary E2E (`@pytest.mark.fullstack`)**
   - **Web UI Browser E2E (`test_e2e_webui_browser.py`)**: Headless Playwright Chromium driving setup, all 7 SPA tabs, Swagger UI, password-disabled mode, auth/rate-limiting, CSRF (`X-Bridge: 1`), `Host` header rejection, CR100 subnet blocking, Controller API v1 tokens, and UDP 3481 `ControllerRemote`.
   - **Real AirPlay 2 (`test_e2e_airplay.py`)**: Real `shairport-sync 5.6.3` (`--with-airplay-2`), `nqptp 1.2.9`, `avahi-daemon`, `CastStreamer` multi-reader WAV + real FFmpeg 320k MP3, artwork proxy, and full `CastPlayback` lifecycle (Sonos group targeting, bidirectional volume sync & cap, stale `disc` guard, state capture & restore).
   - **Playback, Grouping, Visibility, Settings & Non-Sonos Relay (`test_e2e_playback_backends.py`)**: Live `zoneplayers.py` + `FakeHousehold`, multi-room grouping, `GroupRenderingControl`, native EQ/LED/`OutputFixed` lockout, Stock Speaker Settings SMAPI (`createItem`), `SIGHUP` live reload preserving PID, zero-room fallback, `bridge_runtime`, `spotify_media`, and real FFmpeg `RelayStreamer`.
   - **Native Radio & Global Alarms (`test_e2e_radio_alarms.py`)**: Local RadioTime/OPML + HLS/M3U/PLS + Zippopotam + MusicBrainz/CoverArtArchive servers, real FFmpeg `RadioTranscoder` + `192.168.69.*` TAP guard, OPML fault & HTML trap rejection, SQLite WAL `AlarmService` (DST spring-forward skip & fall-back fold=0, snooze `0:9:0`, ownership revocation, clock-offset sleep timer preservation).
   - **Smart Devices & UI Events (`test_e2e_smart_devices.py`)**: Live `zoneplayers.py` + `FakeHA`, `SD:` browse + `r:sdView` tokens, climate capability gating (`CR100_DevicesAvailable:climate`), `CR100_UIEvent` idempotency & UPnP 402 conflict, lights/groups/dimming/switches/toggle helpers/fans/scenes/dual-setpoint thermostat deadband, stale view `list_changed`, GENA notify feedback.
   - **HA Backend, Bridge Queue, Non-Sonos AirPlay & `VOLUME_HOLD` Regression (`test_e2e_ha_and_bridge_player.py`)**: `HABackend` + `ha_client` + `ha_content` + `ha_linein`, `SonosContent` + `SonosQueueArt` SSRF guard, `BridgeQueue` Sonos modes & persistence, `CastPlayback` on an off non-Sonos HA speaker (`turn_on` -> WAV -> restore), and `VOLUME_HOLD` expiry GENA re-notification regression.
   - **Spotify (`test_e2e_spotify.py` & `test_e2e_spotify_deep.py`)**: PKCE OAuth & 0600 token store, SMAPI per-controller locked menus & `on_locked` notices, playback URI/DIDL identity & DTD hardening, `SpotifyAutoplay`, `spotify_folders` nested parsing & tearing protection, `zeroconf_browse` RFC 6762 mDNS parsing, live `SmapiStub`, and AES-128-CBC `music_service_events`.
   - **Netstart Pairing, Web UI REST APIs & Stock Bootstrap (`test_e2e_pairing_and_webui_apis.py`)**: RSA-1024 PKCS#1 v1.5 `netstart_pair` + `link_pairing` channel-hop request validation, live `webui.py` pairing backup v2 export, Radio/Alarms/AirPlay/Spotify REST APIs (verifying autoplay-only live updates without SIGHUP), and `stock_bootstrap.BootstrapManager` guards.
   - **Online Updates, Legacy TLS RC4, Bridge Updater, Stock Bootstrap & Flash (`test_e2e_updates_flash.py`)**: `update_acceptance_fixture --self-test`, real R29 `.upd` validation & force-prompt safety guard, OpenSSL TLS 1.0 + pure-Python RC4-SHA TLS 1.0 + TCP 4444 transport, `BridgeReleaseUpdater` against local GitHub server, `RoomIsolation` crash recovery, and `cr100_flash` `PayloadServer` IP allowlist.
   - **SonosNet 802.11 Link, CCMP, Durable PN, Nexmon & Packaging (`test_e2e_sonosnet_service.py`)**: IEEE 802.11-2016 Annex J.6.4 CCMP self-test, crash-safe `PacketNumbers`, Auth/Assoc/CCMP-over-socketpair, `previous_key` rollback & confirmation, replay rejection, PS-Poll delivery, forget reload, `HardwareClock`, `nexmon_power`, `radio_platform`, `distribution.copy/archive`, and `bridge_service.validate_state`.

## Running

```bash
# Fast full-stack E2E suite (Playwright + AirPlay 2 + live processes, ~30s)
.venv/bin/python tests/e2e/run_e2e.py --mode fullstack

# Real CR100 + Latest ZP80 emulator E2E suite (requires passwordless sudo + emulator images)
.venv/bin/python tests/e2e/run_e2e.py --mode emulator

# All E2E suites (fullstack + emulator) with combined subprocess coverage
.venv/bin/python tests/e2e/run_e2e.py --mode all --coverage

# Everything (existing 123 unit test modules + fullstack E2E + emulator E2E) with combined coverage
.venv/bin/python tests/e2e/run_e2e.py --mode everything --coverage
```

## Environment overrides

- `CR100_EMULATOR_ROOT`: path to `Cr100-Emulator` checkout (default `/home/daniel/projects/Cr100-Emulator`)
- `ZP80_EMULATOR_ROOT`: path to `ZP80-7.1/full-system` directory (default `/home/daniel/projects/ZP80-7.1/full-system`)
- `ZP80_QEMU`: path to patched ZP80 `qemu-system-sh4` binary
- `QEMU_SH4`: path to standard `qemu-system-sh4` binary for CR100
- `CR100_E2E_CACHE`: cache directory for prepared read-only CR100 baseline images (default `/tmp/cr100-e2e-cache`)
