# Online Updates

The bridge routes the CR100's original **System Settings → Online Updates**
to the firmware explicitly armed for that paired controller, or — when no
controller firmware is armed — checks the selected GitHub update channel for a
newer bridge commit. When a newer commit is available,
the bridge offers it as a Sonos system/player update (model 1 only) while
leaving controller firmware unchanged. Without an armed controller package or
available bridge commit, a fresh inert manifest retains the current player
persona and controller version while omitting controller firmware, so the exact
v2 native guard reports no update. An empty UpdateItem would instead display a
native connection error.

The implementation is present in this checkout. This document does not assert
that a physical controller has been flashed with custom firmware.

## Upload and offer controller firmware

Open **Controllers** in the authenticated web UI. Each paired controller has one
**Firmware** row showing what the controller runs and any update under way.

For controllers running custom firmware, **Update to** downloads the latest
stable release from the signed catalog. **Reinstall** appears when the same
release is already installed. The bridge checks the package against the
catalog before staging it. If the server is unreachable, the bridge can reuse
an unexpired, verified catalog and a cached package.

To install a withdrawn release, upload the `.upd` file directly. When its
SHA-256 matches a known withdrawal, the bridge shows a warning and waits for
**Offer anyway** or **Discard**. Existing signature checks still apply.
Manual uploads work without catalog access. The bridge can only warn about
withdrawals it has learned from a signed catalog.

1. Select **Upload .upd** and choose the controller's `.upd` file, or select
   **Use firmware on bridge** when an administrator has placed an image at
   `firmware/controller.upd` beside the bridge configuration file. A new image at
   that path becomes available without a code update. Uploads are limited to
   16 MiB. The bridge verifies the package and reads its embedded internal
   version; the filename does not determine the target.
2. A verified package without a withdrawal warning is offered to that controller immediately. If the vendor
   signature cannot be verified, or the package is custom firmware for a
   controller that still looks stock, the browser asks once before offering it.
   Declining discards the upload.
3. On the CR100, open **System Settings → Online Updates**, then keep the
   controller docked and follow the native confirmation. The controller
   downloads the unchanged firmware and invokes its own installer. A stock
   controller requires vendor-signed firmware; for a first custom install use
   **Install custom firmware** in the same row (see
   [STOCK-BOOTSTRAP.md](STOCK-BOOTSTRAP.md)).

The web UI reports upload progress and validation errors inline and refreshes
pending-update status. The offer carries both the uploaded package's SHA-256
identity and an identifier for this selection. If another administrator
replaces the upload, even with identical bytes, the earlier confirmation is
rejected. Cancelling a completed transfer cannot undo a confirmed installation.

**Cancel update** withdraws the offer before the download starts. During the
tracking window, **Cancel tracking** withdraws the offer, blocks new download
requests for it, and ends tracking on the bridge. A transfer already in progress
can continue, and the CR100 can finish installing any firmware it has received.

An interrupted firmware HTTP delivery marks that selection failed and reports
the error inline; upload the firmware again to retry. A late failure from an old
transfer cannot fail a replacement package staged for the same controller.

## Show the update prompt on RE100

An armed controller firmware offer adds **(update available)** to the CR100’s
Online Updates menu. Uploading a file for review leaves it unannounced until
it is offered. Cancelling or expiring the offer clears the notice.

For an online RE100 that supports it, click **Show update prompt** in the
Firmware row. Starting with RE100 R28, the prompt reads **A software update is
ready for this controller. Press OK to review the update.** The controller then
checks the offer and displays its native installation confirmation.

## Legacy 4.3 compatibility-floor prompt

The legacy compatibility-floor prompt is available through the API only
(`force: true` on `/api/controllers/<mac>/firmware/install`). It requires known
firmware 4.3 (`24.1-*`).
It is disabled for 4.3.2 (`25.2-*`), later versions, other unsupported versions,
and unknown firmware. The API also rejects those forced requests without
raising a compatibility requirement. Manual installation remains available.

On supported 4.3 it changes only the selected controller's advertised
compatibility requirement long enough to request the stock prompt.
Other controllers keep their normal compatibility range. It does not bypass
the controller's signature checks or turn a confirmation into an automatic installation.

This limit follows an observed stock 4.3.2 failure: forcing its compatibility
requirement displays "Your software no longer supports this CR100" and reduces
Settings to About My Sonos System, Factory Reset Controller, and Turn Off
Controller. Online Updates is missing in that state. A force prompt on 4.3.2
would therefore hide the very updater the user needs. Leave 4.3.2 compatible and
use **System Settings → Online Updates** through the manual path. Persisted
forced selections for unsupported or unknown firmware are released during
recovery rather than restoring that mismatch.

The temporary requirement is a one-shot prompt lease lasting at most **120
seconds**, within the armed install's own expiry. It is released as soon as the
controller starts `CheckForUpdate`, before the later confirmation. That timing
matters: cancelling a native update confirmation does not send a separate HTTP
cancellation callback. Keeping the higher requirement until firmware download
would leave a user who chose Cancel facing repeated update-required prompts.

After the check acknowledges a supported 4.3 prompt, the package stays armed for
a manual retry through Online Updates, while ordinary controller use becomes compatible
again. The web UI distinguishes the requested prompt from a currently active
prompt and explains the manual retry. A released prompt is described as no
longer active; release through expiry or restart is not called an acknowledgement.
Web cancellation, prompt-lease expiry, update failure/expiry, download start,
and update-service restart also restore
the ordinary compatibility requirement. A restart retains valid staged
firmware for a later manual check; it does not reactivate the old forced prompt.

An uploaded, unarmed package expires after seven days. An armed selection
normally expires after 24 hours. Download tracking has a separate 30-minute
window. Expiry stops offering the selection and clears the force requirement.
Upload and review the firmware again when the UI requests a fresh upload.

Reconnecting is not evidence of installation. For a different-version attempt,
the bridge marks completion after delivery starts and that same controller later
reports the selected target, provided the known versions at arming and download
start both differed from that target. A missing baseline does not prove a
transition. A controller reporting its old version, or a different lower
version, is not marked complete merely because it reconnected. Such reports do
not renew the force-prompt lease: checking acknowledges it, and its 120-second
limit still applies. Reporting the selected target before download leaves the
selection armed and does not mark the update complete.

## Upgrades, downgrades, and identical versions

The package must identify Sonos manufacturer 1, handheld model 2 (CR100),
and a valid internal version, and contain the controller kernel/root filesystem.
Player firmware and malformed packages are rejected. Modified or unsigned
packages show a warning and require explicit consent tied to the reviewed
package before installation can be armed. That consent persists for delivery.
The bridge records the complete package's SHA-256 and rechecks its structure
and identity before arming and delivery. The controller's own installer
performs its normal authentication and hardware compatibility checks.

The stock CR100 supports selecting a different older version. When that older
target reaches its native installer handoff, the application adds uppercase
`-F`. That is the stock downgrade route, and it retains signature checks. The
web checkbox controls whether to show a prompt; it is separate from this native
downgrade flag.

An identical-version selection shows an inline warning that the stock update
flow may skip reinstalling it. **Install** remains available without an extra
checkbox or confirmation. The bridge arms and offers the selected package with
its real embedded version; it does not fabricate a different version. Reporting
that version before download leaves the selection armed for an install attempt.
After downloading, ordinary target-version reports leave an identical-version
attempt in `downloading`, available for another download/check until cancellation
or expiry. A catalog withdrawal blocks new downloads while the bridge tracks
any transfer already underway. The stock version cannot distinguish custom builds.

V3 adds package-specific installed-movie evidence. Validation extracts the single
canonical `cfw3:<64 lowercase hexadecimal digits>` literal from the staged
package's actual `/opt/swf/MainUI.swf`, storing it as `cfw_build_id`. The newly
started movie reports it through `SetString('CR100_CFWBuild', ...)`. Only the
paired controller with a completed transfer, exact expected build marker,
and reported target version can complete that selection. A matching heartbeat
from the already running build cannot establish a successful reinstall. The
bridge keeps such attempts unconfirmed. A label such as `v3`,
a marker from a different image, another controller, or a version-only report
cannot do so. V2 packages without a marker remain honestly unverified and
retryable. This is a cooperative startup receipt on the paired controller
network, not a cryptographic device-attestation protocol.

The original native UI updates the controller before selected players. A proven
controller completion therefore retains a separate, bounded authorization for
virtual-player recovery under that same current record/token. An exact installed
movie marker or a validated different-version transition can support this lease;
a legacy same-version completed flag cannot. Ordinary checks still return an
inert no-update manifest and completed packages cannot be downloaded. A cached
old recovery manifest contains model 1 only, avoiding another same-version
controller handoff. The lease expires at the earlier original offer/download
deadline; cancellation, rearming or replacement invalidates it at every phase.
Controller-scoped ZoneGroupTopology notifications provide that recovery item in
`AvailableSoftwareUpdate`, including the first notification after boot. The
native recovery waits for this event before fetching its saved manifest. The
same event advertises armed offers. Recovery uses a distinct manifest URL
under the original token so the controller fetches the player-only manifest.
The original URL also remains valid for pending recovery.

An empty event leaves the CR100's previous update cached. When an offer is
cancelled, expires, fails or is replaced by a file awaiting review, the bridge
advertises a fresh no-update manifest to that controller. The URL stays stable
across repeated notifications and reconnects until the next offer or bridge
restart. It uses the controller's known version, omits model 2 and authorizes
no download or player session. Manual checks have independent URLs. Staging
a file alone never advertises an install. A notice alone does not open a popup.

Installed v2 controllers can also select virtual players while planning a
controller update. Their exact active controller token authorizes no-op player
sessions: only the paired source, emitted internal URL, currently visible UDN,
Flags 0/2, and empty ExtraOptions are accepted. The normal ordered
HELLO/DOWNLOAD/FLASHWRITE/REBOOT exchange refreshes accepted players' BootSeq and
discovery at the current common software persona. It does not advance the bridge
version, call a real backend, reboot the Pi, or complete the controller receipt.
Only accepted participants are required, including a subset or a later selected
player sharing an IP. Cancellation, rearming, expiry, disappearing players and
source rebinding invalidate the relevant session. A retry uses a fresh internal
transport identity so an old socket cannot modify it.

This bridge compatibility path preserves v2's explicit model-match controller
guard and native eligibility checks. Omitting the player image alone is not a
safe replacement: the stock planner can fall back to generic image information.

## Messages on the CR100

The local `GetOnlineUpdateMessage` reply supplies text appropriate to the
selected path:

| Path | Introduction/confirmation | Choices |
| --- | --- | --- |
| Official controller firmware | Identifies a vendor-signed Sonos image, its internal version and the CR100 as the target | Install official firmware / Keep current firmware |
| Custom controller firmware | Shows the known release (for example R15) alongside the internal version; explains that the first installation from stock needs the bridge's one-time **Install custom firmware** setup | Install custom firmware / Keep current firmware |
| Unverified controller firmware | States that the bridge cannot identify the package as official or a custom release | Install unverified firmware / Keep current firmware |
| Controller downgrade | Names the firmware origin and older target in the introduction and confirmation | Install older firmware or the origin-specific choice / Keep current firmware |
| Bridge update | Identifies the CR100 Bridge as the target and says the controller firmware stays unchanged | Update bridge / Later |
| Cancelled/expired selection | The staged update is no longer available | Back to settings only |
| Selected version already installed | Controller update introduction; target firmware and docking instruction | Install firmware / Keep current firmware |
| Another bridge update is active | Another controller is updating the bridge | Back to settings only |

The customizable choice labels are menu rows selected with the physical OK
button. They do not rebind the three physical soft keys. The original firmware
continues to supply checking, progress phases, caution, error, and completion
wording. Both intro header and body must be present for the optional intro.
Headers/choice labels have 40-byte text bounds and bodies 511-byte bounds after
the terminating NUL is reserved; visible wrapping still needs to fit the screen.

The bridge reads the package itself. A verified Sonos signature identifies official
firmware. For a self-describing custom release, the bridge verifies the project's
signature on its release label and checks that its build ID matches the one in
the packaged controller UI. A future build signed with the same project key can
therefore display its release during upload and installation on the same bridge.
Earlier custom packages use their known build IDs for a release label. The stock controller's normal updater cannot install a development-
signed custom package on its own. Its first custom installation uses the bridge's
guided one-time setup; later custom releases can use Online Updates.

The service deliberately advertises hostname-based `UpdateURL` values. The
stock application skips `GetOnlineUpdateMessage` for certain literal numeric
HTTP prefixes, including `http://192.168.` and `http://10.`. A direct private-IP
update URL can therefore use the stock generic confirmation without fetching
the custom text. Hostnames resolve locally as described below.

## Bridge self-updates and demonstration mode

When no controller `.upd` is armed for the requesting controller, `CheckForUpdate`
queries the selected branch on GitHub (`DanielDavis05/Cr100-Bridge`) via
`tools/bridge_updater.py` and compares the remote commit SHA against the running
build's `build-info.json`:

1. If a newer commit exists, the manifest offers a `model="1"` system update
   without any `model="2"` image, and `system_version` matches the controller's
   own version so the controller leaves its own firmware untouched.
2. Selecting **Update bridge** on the CR100 drives `BeginSoftwareUpdate` and
   TCP port 4444 (`HELLO`, `DOWNLOAD`, `FLASHWRITE`, `REBOOT`):
   - `DOWNLOAD` fetches the GitHub commit archive once per job, verifies its
     structure, and stamps `build-info.json`.
   - `FLASHWRITE` stages a new `/opt/cr100-bridge/releases/release-*` tree,
     builds its `.venv` and verifies imports. The running release stays selected.
   - Once all participants reach `REBOOT`, the updater installs the new unit
     and CLI files and switches `/opt/cr100-bridge/current`. An independent
     worker restarts the web UI and bridge supervisor. `DoPostUpdateTasks`
     can bring the restart forward.
3. Both web and controller installations stay in `restarting` until the worker
   verifies the running release, web session endpoint and player status.
   On failure the worker restores the previous release and host files and
   restarts the services. If recovery is interrupted, the saved activation
   record and backups allow recovery to resume on startup.

The explicit laboratory `UpdateService.check(..., demonstration=True)` path
retains the simulated stub behavior (`stub=True`) for offline tests without
network requests or disk changes. Real Sonos/Home Assistant speakers are never
firmware-update targets. Controller model-2 firmware is left unchanged on both
paths: bridge manifests omit model 2.
Only an active, armed controller package selection emits a model-2 image,
including when that selected package has the same version as the controller.
This also prevents a custom controller that supports same-version reinstall
from treating an unarmed current-version placeholder as an installation offer.
Stock clients can use both the generic `UpdateItem.Version` and the manifest's
`system_version` as controller fallbacks when model 2 is absent. On the
bridge path both defaults use the requesting controller's known current
version. Setting only the manifest header is insufficient: the native stock
4.3.2 control still attempted a controller handoff in that case. With both
defaults equal to its current version, it reported no update when the explicit
model-1 image was also unchanged. The model-1 image and coordinator still carry
the bridge update's actual player target. When the controller version is
unknown, the bridge keeps the existing generic defaults rather than inventing
a controller version. Armed controller packages retain their existing generic
version, header and explicit model-2 target.

Under **Bridge → Software**, **Update channel** controls both web and CR100
bridge update checks. **Release** uses `master` by default, with a fallback to
the repository's default branch. **Dev** uses `dev`. Changing channels checks
immediately and asks before installing an available build. You can decline
the prompt and use **Install update** later. The web UI works without a paired
controller.

After installation, the Software page reloads when the new build responds.
Each build uses its own web asset URLs, so you can leave the browser cache
alone. Other open tabs offer **Reload** when they detect the update and
still have access. If the bridge requires a password, sign in again after
the restart.

When switching from Dev to Release, **Go back now** offers the current
Release build even if it is older. **Switch after merge** keeps offering Dev
updates until a check finds that Release contains both the Dev tip from when
you made the request and the currently installed commit. The bridge then
switches to Release and uses it for future checks. A regular merge or
fast-forward preserves the commit history used by this check. Squash and
rebase merges rewrite the commit IDs it checks.

The channel preference is stored in `bridge-config.json`. The existing
`updates.repo` and `updates.branch` settings override the repository and
Release branch. An existing `updates.branch` of `dev` selects Dev until a
channel preference is saved.

The authenticated `/api/updates` endpoint reads the coordinator receipt for
bridge update status, target commit, phase, percentage, and errors. The
internal simulated player version (`34.16-*`) is incremented per bridge update
so the CR100 triggers native discovery/reboot completion; the actual Git
commit identity is tracked in `build-info.json` and shown in About My Sonos
System.

## Local DNS and listeners

The managed bridge's `dnsmasq` helper serves **only `sonos0`**, bound to
`192.168.69.1`. DHCP advertises that address as the controller's DNS server.
It uses `--no-resolv` and `--no-hosts`, and supplies local address mappings for:

```text
update.sonos.com
update-firmware.sonos.com
system-api.sonos.com
```

Those names resolve to `192.168.69.1` on the controller network. This does not
change the main LAN's DNS, the host's resolver configuration, or its hosts file.
It does not create a wildcard mapping for all Sonos domains or forward other
DNS names through the host resolver.

| Port | Listener/use |
| --- | --- |
| UDP/TCP 53 | Private `sonos0` DNS mappings |
| TCP 80 | Controller-specific manifests and unchanged staged firmware |
| TCP 443 | Local TLS 1.0-compatible `GetOnlineUpdateMessage` endpoint |
| TCP 4444 | Native player-update command/progress sessions on virtual component addresses |

The existing virtual-player SOAP listeners on TCP 1400 and administrative web UI
on TCP 8080 keep their separate roles. The administrative web UI refuses access
from the controller network. The legacy TLS listener is limited to the private
controller-side address; its generated local certificate is not the vendor's
firmware signing key.

On the first installation of this DNS-aware bridge version, a CR100 with an old
DHCP lease can still hold its earlier DNS configuration. **Renew its lease or
reconnect the controller's network connection** so it receives
`192.168.69.1` as DNS. A browser using the Pi's ordinary LAN connection does not
exercise this private DNS path.

## Authorization, state, and evidence

Uploads, Install, Cancel, and status reads use the existing authenticated web
session; writes also require the `X-Bridge` request header. Uploads stream to a
bounded temporary file before validation. Staging is keyed by paired controller
MAC, while update manifests/packages are bound to that controller's resolved
source identity and unpredictable selection token. Another controller cannot
reuse the offer or fetch its package by copying the URL. Administrative status
does not expose those tokens or internal package paths. This is isolation on the
bridge's paired private network, not an assertion of a new cryptographic
controller-authentication handshake.

State lives in `controller-updates/` beside `bridge-config.json`: controller
receipts in `state.json`, verified content-addressed packages, a local TLS
certificate/key under `tls/`, and separate virtual-player compatibility or bridge
demonstration receipts in `bridge.json`.
Pairing state remains in its separate file. State updates use locking and atomic
replacement so the web UI and player process share one selection. Failed or
corrupt state cannot permanently raise controller compatibility requirements.

Implementation entry points are [webui.py](../../tools/webui.py),
[online_updates.py](../../tools/online_updates.py),
[update_service.py](../../tools/update_service.py),
[update_transport.py](../../tools/update_transport.py), and the managed DNS command
in [bridge_service.py](../../tools/bridge_service.py). The offline tests cover
authenticated HTTP staging, signature/model/version validation, controller
isolation, lifecycle/expiry, temporary-prompt recovery, update protocol framing,
and serialized bridge jobs. See [test_webui_updates.py](../../tools/test_webui_updates.py),
[test_online_updates.py](../../tools/test_online_updates.py), and the update service
and transport tests beside them.

The disposable [update_acceptance_fixture.py](../../tools/update_acceptance_fixture.py)
supports production-handler host regressions and a native emulator peer. Run
`python3 tools/update_acceptance_fixture.py --self-test` for the host matrix.
Serving requires a dedicated `--state-dir`; it creates simulated rooms plus the
Bridge/About component with no connected backend. For a private native lab, use
explicit `--bind`, `--controller-address`, `--controller-mac`, `--household`,
`--soap-port 1400 --http-port 80 --tcp-port 4444 --ssdp`, and the actual reviewed
`--package`. Unverified packages require `--allow-unverified`. Package delivery is
refused by default so acceptance can intercept the original installer handoff.
`ready.json` records listener/component addresses; `snapshot.json` records
sanitized controller and player receipts, persona, and BootSeq. This fixture does
not patch firmware or intercept the installer itself. A native run must retain
its own exact executable/package hashes and handoff evidence; passing host
regressions does not establish native acceptance.

## Production integration acceptance in the emulator

Tests against the production update manager, service, serializer, and update
command handlers established these results with the original controller
application:

| Stock controller | Observed result | Evidence |
| --- | --- | --- |
| 4.3.2, manual downgrade | Custom confirmation, native `-F` installer handoff, then an authenticated download accepted by the stock installer's check-only mode | `22-stock432-production-intro.png`, `23-production-downgrade-upgradeurl.txt`, `24-production-authenticated-check-only.json` |
| 4.3, optional force prompt | Actionable native prompt; checking released the compatibility floor before the lease expired; Cancel returned to rooms while the firmware stayed armed for manual retry | `30-stock43-force-zones.png`, `33-stock43-after-force-check.json`, `35-stock43-forward-confirm.png`, `36-stock43-confirmation-cancel.png`, `37-stock43-cancel-floor-status.json` |
| 4.3, bridge demonstration | Both the room and Bridge/About components ran the native update command session; the common simulated version advanced from `34.16-37101` to `34.16-37102`; the controller showed **Update complete** and kept firmware `24.1-75101` | `42-stock43-production-bridge-check.png`, `44-production-bridge-progress-*.png`, `45-production-bridge-result-state.json`, `47-production-bridge-post-reconnect.png` |
| 4.3.2, unsafe forced compatibility mismatch | Retirement notice and Settings without Online Updates; this test established why production now refuses this force request | `05-stock432-forced-floor-later.png`, `07-stock432-forced-settings.png` |

These files are in the separate emulator workspace under
`cr100-emulator/research_update/production-2026-11-03/evidence/`. Restoring the
normal compatibility floor admitted the unchanged controller back into rooms;
that is distinct from completing a firmware installation.

The emulator's SH4 Python lacks `_ssl`, so its native TLS 1.0/AES256-SHA request
used a research TLS relay carrying the production service's serialized message.
Separate loopback tests exercise the production TLS listener and generated
certificate. The emulator result does not claim a direct connection to that
Python TLS listener.

Controller firmware tests intercepted the flash boundary. Check-only
authentication and native installer handoff do not establish physical flashing,
auxiliary MCU programming, or reboot into the selected version. Earlier research
also established stock 4.3/4.3.2 custom confirmations and forward/reverse handoff;
the production tests above are the acceptance evidence for this integration.
