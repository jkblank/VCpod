"""Real device discovery: finds a currently-mounted iPod matching a
profile's `device` config (common.models.DeviceMatch).

Assumes the device is already mounted (auto-mounted by the desktop
environment, as has been true throughout the M6 spike) — detecting a new
connection and mounting it is M9's job ("automation"), not this one.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from common.models import DeviceMatch, ProfileConfig
from vcsync.device.info import DeviceInfo, enrich

_MOUNT_FSTYPES = ("vfat", "hfsplus")
_MOUNTS_PATH = "/proc/mounts"

# Matches a whole-disk device path off a partition path: /dev/sdc2 ->
# /dev/sdc, /dev/nvme0n1p2 -> /dev/nvme0n1 (iPods are always plain USB
# mass storage, so only the sdX form is ever hit live, but nvme is
# handled too rather than assuming one shape). Needed by eject_device —
# `udisksctl eject` operates on the whole drive, not a partition.
_PARENT_DRIVE_RE = re.compile(r"^(/dev/(?:[a-z]+|nvme\d+n\d+))p?\d+$")

# /proc/mounts escapes space/tab/newline/backslash in paths with octal
# codes — confirmed live these appear in real mount point names (a real
# volume label with a space, mounted at ".../JOHN'S IPOD" for example,
# would otherwise be misparsed by a naive whitespace split).
_MOUNT_ESCAPES = {
    "\\040": " ",
    "\\011": "\t",
    "\\012": "\n",
    "\\134": "\\",
}


class DeviceNotFoundError(Exception):
    pass


def _unescape_mount_path(raw: str) -> str:
    for escaped, char in _MOUNT_ESCAPES.items():
        raw = raw.replace(escaped, char)
    return raw


def iter_candidate_mounts(mounts_path: str = _MOUNTS_PATH) -> list[tuple[str, str, str]]:
    """Returns (block_device, mount_point, fstype) for every currently
    mounted vfat/hfsplus filesystem — the two real click-wheel iPod
    filesystem types, depending on generation/format."""
    candidates: list[tuple[str, str, str]] = []
    with open(mounts_path, encoding="utf-8") as f:
        for line in f:
            parts = line.split()
            if len(parts) < 3:
                continue
            device_path, mount_point, fstype = parts[0], parts[1], parts[2]
            if fstype in _MOUNT_FSTYPES:
                candidates.append((device_path, _unescape_mount_path(mount_point), fstype))
    return candidates


def _iter_unmounted_removable_partitions() -> list[str]:
    """Every vfat/hfsplus-formatted partition currently on the system
    that ISN'T already in /proc/mounts. Lists devices via `lsblk`, but
    takes each filesystem type from `blkid -p`: inside the web-gui-backend
    container `lsblk` reports an empty FSTYPE for a freshly plugged iPod, so
    the iPod was never offered for mounting there. Used by
    mount_candidate_devices() to find things worth auto-mounting."""
    result = subprocess.run(["lsblk", "-rno", "PATH"], capture_output=True, text=True, check=False)
    already_mounted = {device_path for device_path, _mount_point, _fstype in iter_candidate_mounts()}
    unmounted = []
    for device_path in result.stdout.split():
        if device_path in already_mounted:
            continue
        probe = subprocess.run(
            ["blkid", "-p", "-o", "value", "-s", "TYPE", device_path],
            capture_output=True, text=True, check=False,
        )
        if probe.stdout.strip() in _MOUNT_FSTYPES:
            unmounted.append(device_path)
    return unmounted


def mount_candidate_devices() -> list[str]:
    """Best-effort auto-mount: mounts every currently-unmounted vfat/
    hfsplus partition via `udisksctl mount`, which auto-picks a sensible
    mount point (e.g. /run/media/<user>/<label>) — so find_matching_device
    has something to scan even when nothing has auto-mounted it yet.

    This exists for auto-sync specifically (confirmed live: a udev-
    triggered run has no guarantee any desktop session's auto-mount
    daemon actually mounts the device — unlike an interactive `sync`
    invocation, where a human has typically already seen the device
    appear in their file manager, mounted, by the time they run the
    command). `find_matching_device` itself still just scans whatever's
    mounted, same as before, for that reason — call this first if you
    can't rely on it already being mounted.

    Failures for individual devices are swallowed, not raised: an
    unrelated USB drive that can't be mounted (permissions, no udisks2
    policy for a headless/root context, corrupt filesystem, etc.) must
    never block finding the actual iPod. Returns the block devices this
    call actually mounted (for logging), not ones already mounted
    before it ran.
    """
    mounted: list[str] = []
    for block_device in _iter_unmounted_removable_partitions():
        result = subprocess.run(
            ["udisksctl", "mount", "-b", block_device], capture_output=True, text=True, check=False
        )
        if result.returncode == 0:
            mounted.append(block_device)
    return mounted


def is_ipod_mount(mount_point: str) -> bool:
    """Confirms a candidate mount is really an iPod, not an unrelated
    vfat/hfsplus volume (e.g. an EFI system partition — confirmed live
    this exact false-positive case exists on this machine). Some
    candidates (like /boot/efi, typically root-only readable) raise
    PermissionError from Path.is_file() rather than returning False —
    confirmed live — so this treats "can't even read it" the same as
    "not an iPod" instead of letting the error propagate and abort the
    whole device scan over one unrelated, inaccessible mount.

    Accepts either the stock-firmware marker (iPod_Control/Device/SysInfo)
    or a Rockbox install's own `.rockbox/` directory — Rockbox is normally
    installed alongside, not instead of, the original Apple bootloader/
    filesystem, so a Rockbox-loaded device is expected to still carry
    iPod_Control too, but this doesn't assume that: a `.rockbox/`-only
    device (no iPod_Control at all) is still recognized. Unverified
    against a real Rockbox-loaded device as of this writing — see the
    "Rockbox support" plan's open questions.

    A real iPod Nano 7G (synced once via real iTunes on Windows) has
    neither SysInfo nor SysInfoExtended in iPod_Control/Device at all —
    confirmed live, contradicting the older libgpod-era assumption that
    Nano 6G/7G at least ship SysInfoExtended. Its iPod-ness instead shows
    up under iPod_Control/iTunes: `iTunesCDB` (its compressed database)
    and `iTunes Library.itlp/` (the SQLite databases vcsync's
    `uses_sqlite_db` capability already knows how to write). Checking for
    either alongside the existing checks lets this device pass the filter
    without weakening it for anything else — neither marker is plausible
    on an unrelated vfat/hfsplus volume like /boot/efi."""
    try:
        base = Path(mount_point)
        return (
            (base / "iPod_Control" / "Device" / "SysInfo").is_file()
            or (base / "iPod_Control" / "Device" / "SysInfoExtended").is_file()
            or (base / "iPod_Control" / "iTunes" / "iTunesCDB").is_file()
            or (base / "iPod_Control" / "iTunes" / "iTunes Library.itlp").is_dir()
            or (base / ".rockbox").is_dir()
        )
    except OSError:
        return False


def read_volume_label(block_device: str) -> str:
    """Reads the real FAT volume label directly from the block device via
    `lsblk` — confirmed live this returns the true label (apostrophe
    intact) even when unmounted, unlike the mount point directory name,
    which udisks2 sanitizes (e.g. "JOHN'S IPOD" -> "JOHN_S IPOD") and
    would silently fail to match a profile's configured match_value."""
    result = subprocess.run(
        ["lsblk", "-no", "LABEL", block_device],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip()


def find_matching_device(match: DeviceMatch) -> DeviceInfo:
    """Scans currently-mounted volumes for the one matching a profile's
    device config, returning a fully enriched DeviceInfo for it.

    Raises DeviceNotFoundError if no connected, mounted iPod matches.
    """
    for block_device, mount_point, _fstype in iter_candidate_mounts():
        if not is_ipod_mount(mount_point):
            continue

        if match.match_by == "volume_label":
            if read_volume_label(block_device) != match.match_value:
                continue
            info = DeviceInfo(path=mount_point)
            enrich(info)
            return info

        if match.match_by == "serial":
            info = DeviceInfo(path=mount_point)
            enrich(info)
            if match.match_value in (info.serial, info.firewire_guid):
                return info

    raise DeviceNotFoundError(
        f"no connected, mounted iPod matches {match.match_by}={match.match_value!r}"
    )


@dataclass
class ConnectedDeviceInfo:
    """The subset of a connected iPod's identity relevant to filling in a
    profile's device.match_by/match_value -- deliberately its own small
    dataclass rather than reusing iopenpod's DeviceInfo directly, since
    DeviceInfo has no volume_label field (its mount_name/ipod_name are
    different things than the raw FAT label read_volume_label() reads,
    which is what device.match_value actually needs for match_by:
    volume_label) and carries many other fields irrelevant here."""

    path: str
    volume_label: str
    serial: str
    firewire_guid: str
    model_family: str
    generation: str
    model_number: str
    capacity: str
    # Real filesystem usage (shutil.disk_usage on the mount path) --
    # additive fields alongside `capacity` (a formatted-string total
    # from iopenpod's own DeviceInfo), not a replacement, so existing
    # `identify-device` JSON consumers are unaffected. Used by the web
    # GUI's Overview dashboard for a real "118.4 of 149.2 GB" figure
    # instead of a guessed/cached one.
    used_bytes: int
    free_bytes: int


def _disk_usage(mount_point: str) -> tuple[int, int]:
    """(used_bytes, free_bytes) for the filesystem at mount_point.
    Best-effort: a device that's disappeared between being listed and
    this call (rare, but real -- a fast eject/replug) shouldn't crash
    the whole identify-device response over one now-stale entry."""
    try:
        usage = shutil.disk_usage(mount_point)
        return usage.used, usage.free
    except OSError:
        return 0, 0


def iter_connected_devices() -> list[ConnectedDeviceInfo]:
    """Every currently-mounted iPod, identified -- for surfacing a
    connected device's serial/volume_label/model to a human (e.g. a
    profile-setup UI's "detected now: ..." flow), unlike
    find_matching_device, which matches against one specific profile's
    DeviceMatch and raises if nothing matches. Returns an empty list,
    never raises, when nothing's connected.

    Does not auto-mount first -- call mount_candidate_devices() before
    this if the caller can't rely on the device already being mounted
    (same convention find_matching_device already follows)."""
    devices: list[ConnectedDeviceInfo] = []
    for block_device, mount_point, _fstype in iter_candidate_mounts():
        if not is_ipod_mount(mount_point):
            continue
        info = DeviceInfo(path=mount_point)
        enrich(info)
        used_bytes, free_bytes = _disk_usage(mount_point)
        devices.append(
            ConnectedDeviceInfo(
                path=mount_point,
                volume_label=read_volume_label(block_device),
                serial=info.serial,
                firewire_guid=info.firewire_guid,
                model_family=info.model_family,
                generation=info.generation,
                model_number=info.model_number,
                capacity=info.capacity,
                used_bytes=used_bytes,
                free_bytes=free_bytes,
            )
        )
    return devices


class AmbiguousDeviceMatchError(Exception):
    pass


def find_matching_profile(profiles: list[ProfileConfig]) -> ProfileConfig:
    """M9's udev-triggered auto-sync doesn't know in advance which profile
    a newly-connected device belongs to (unlike `sync-orchestrator sync`,
    which always takes an explicit --profile) — this determines it by
    trying find_matching_device(profile.device) per profile, reusing that
    scan/match logic as-is rather than reimplementing it.

    Raises DeviceNotFoundError if no profile's device config matches
    whatever's currently connected. Raises AmbiguousDeviceMatchError if
    more than one profile matches — almost certainly a config bug (e.g.
    two profiles with the same device.match_value), which must be
    surfaced loudly rather than silently syncing the wrong profile's data
    onto someone's iPod.
    """
    matches: list[ProfileConfig] = []
    last_error: DeviceNotFoundError | None = None
    for profile in profiles:
        try:
            find_matching_device(profile.device)
        except DeviceNotFoundError as e:
            last_error = e
            continue
        matches.append(profile)

    if not matches:
        raise DeviceNotFoundError(str(last_error) if last_error else "no profiles configured")
    if len(matches) > 1:
        names = ", ".join(p.profile for p in matches)
        raise AmbiguousDeviceMatchError(
            f"connected device matches multiple profiles: {names} — check "
            "config/profiles/*.yaml for a duplicate/incorrect device.match_value"
        )
    return matches[0]


class EjectError(Exception):
    pass


_UDISKS_DRIVE_LINE_RE = re.compile(r"^\s*Drive:\s*'(/org/freedesktop/UDisks2/drives/[^']+)'", re.MULTILINE)


def _udisks_eject(block_device: str) -> None:
    """Ejects the drive holding block_device via UDisks2's Drive.Eject D-Bus
    method. Raises EjectError on any failure (no udisks tools, polkit refusal,
    the drive reporting it can't be ejected) so the caller can fall back."""
    try:
        info = subprocess.run(
            ["udisksctl", "info", "-b", block_device], capture_output=True, text=True
        )
    except FileNotFoundError as e:
        raise EjectError(f"udisksctl not found: {e}") from e
    if info.returncode != 0:
        raise EjectError(f"udisksctl info failed: {info.stderr.strip()}")
    match = _UDISKS_DRIVE_LINE_RE.search(info.stdout)
    if not match:
        raise EjectError(f"no UDisks2 drive object for {block_device!r}")
    drive_path = match.group(1)

    try:
        result = subprocess.run(
            [
                "busctl", "--system", "call", "org.freedesktop.UDisks2", drive_path,
                "org.freedesktop.UDisks2.Drive", "Eject", "a{sv}", "0",
            ],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as e:
        raise EjectError(f"busctl not found: {e}") from e
    if result.returncode != 0:
        raise EjectError(f"UDisks2 Drive.Eject refused: {result.stderr.strip()}")


def find_ipod_block_devices(sys_block: str = "/sys/block") -> list[str]:
    """Every connected Apple iPod's whole-disk block device (e.g. /dev/sdh),
    found through sysfs. Doesn't depend on the iPod being mounted, which is
    what lets an eject still work after a failed or skipped mount."""
    found: list[str] = []
    for entry in sorted(Path(sys_block).iterdir()):
        try:
            vendor = (entry / "device" / "vendor").read_text().strip()
            model = (entry / "device" / "model").read_text().strip()
        except OSError:
            continue
        if vendor == "Apple" and model.startswith("iPod"):
            found.append(f"/dev/{entry.name}")
    return found


def eject_block_device(block_device: str) -> None:
    """Ejects a whole-disk block device: UDisks2 Drive.Eject first (authorized
    for a local session and root), then the plain eject binary. Raises
    EjectError if both fail."""
    try:
        _udisks_eject(block_device)
        return
    except EjectError:
        pass
    try:
        eject = subprocess.run(["eject", block_device], capture_output=True, text=True)
    except FileNotFoundError as e:
        raise EjectError(f"eject not found on PATH: {e}") from e
    if eject.returncode != 0:
        raise EjectError(f"eject failed: {eject.stdout}{eject.stderr}")


def eject_device(device_info: DeviceInfo) -> None:
    """Ejects the drive via the classic `eject` utility (util-linux),
    not `udisksctl`.

    The actual goal here — confirmed live by eavesdropping the real
    D-Bus traffic with `busctl monitor org.freedesktop.UDisks2` while
    triggering a GUI eject — is UDisks2's `Drive.Eject()`: a desktop file
    manager's eject button makes exactly that one call (no separate
    `Unmount`, no `PowerOff`), and the resulting `PropertiesChanged`
    signal sets the drive's `MediaAvailable=False`/`Size=0` — a SCSI/
    media-layer "the media is gone" signal, which is what gets the iPod
    out of "connected to computer" mode — without touching the USB
    port's power state at all, unlike `Drive.PowerOff()` (an earlier,
    wrong attempt at this: deauthorizes/powers down the port
    electrically, which stopped the device charging).

    `udisksctl eject` would be the direct way to invoke that same
    D-Bus method, but confirmed live: the udisksctl CLI installed here
    has no `eject` verb at all (checked its own usage output — `mount`,
    `unmount`, `power-off`, ... no `eject`), even though the D-Bus method
    it wraps exists. `eject` (util-linux) is used instead — it's the
    long-established standalone tool for exactly this "safely detach a
    removable drive" operation, handles unmounting any mounted
    filesystems on the drive itself first, and doesn't depend on
    udisksctl exposing every D-Bus verb as a CLI subcommand. Not yet
    confirmed to produce the identical MediaAvailable=False signal
    udisksctl's Drive.Eject() does (the device disconnected mid-
    investigation before that could be checked) — worth watching on the
    next real eject."""
    block_device = None
    for candidate_device, mount_point, _fstype in iter_candidate_mounts():
        if mount_point == device_info.path:
            block_device = candidate_device
            break
    if block_device is None:
        raise EjectError(f"device no longer mounted at {device_info.path!r}; can't eject")

    # UDisks2's Drive.Eject first: it's the same call a desktop file
    # manager's eject button makes, so a local desktop session (and root,
    # e.g. the auto-sync unit) is authorized by polkit without a password.
    # Over SSH, polkit refuses it and we fall through to the plain `eject`
    # binary below, which needs root. See notes.md.
    try:
        _udisks_eject(block_device)
        return
    except EjectError:
        pass

    match = _PARENT_DRIVE_RE.match(block_device)
    if not match:
        raise EjectError(f"could not determine parent drive for {block_device!r}")
    drive = match.group(1)

    try:
        eject = subprocess.run(["eject", drive], capture_output=True, text=True)
    except FileNotFoundError as e:
        # Confirmed live: web-gui-backend's minimal container image
        # doesn't install util-linux's `eject` at all -- left uncaught,
        # this crashes the whole process with an ugly traceback right
        # after a real sync had *already* succeeded, since the caller's
        # `except EjectError:` (cli.py) only ever catches this
        # function's own EjectError, not a bare FileNotFoundError.
        # Reporting it the same way every other real eject failure
        # already is here keeps that one graceful "WARNING: could not
        # eject" path the only one that ever needs to exist.
        raise EjectError(f"eject not found on PATH: {e}") from e
    if eject.returncode != 0:
        raise EjectError(f"eject failed: {eject.stdout}{eject.stderr}")
