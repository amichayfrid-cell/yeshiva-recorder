import os
import re
import sys
import json
import time
import shutil
from pathlib import Path
from typing import List, Set, Optional, Dict

import config
from core.file_manager import calculate_sha256, safe_move, get_unique_filepath

try:
    import psutil
except ImportError:
    psutil = None

import glob
import subprocess

_STALE_CLEANUP_COOLDOWN: Dict[str, float] = {}
_STALE_CLEANUP_COOLDOWN_SEC = 300.0
_MOUNT_FAILURE_BACKOFF: Dict[str, float] = {}
_MOUNT_FAILURE_BACKOFF_SEC = 60.0

def decode_hebrew_filename(filename: str) -> str:
    """Decodes improperly encoded Hebrew filenames (CP862/Windows-1255 to UTF-8)."""
    try:
        raw_bytes = filename.encode('latin1')
        for encoding in ['cp862', 'windows-1255', 'iso-8859-8']:
            try:
                decoded = raw_bytes.decode(encoding)
                if any('\u0590' <= c <= '\u05ff' for c in decoded):
                    return decoded
            except UnicodeDecodeError:
                pass
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    return filename

def _get_mounted_paths() -> Set[str]:
    """Reads /proc/mounts and returns the set of currently mounted target paths."""
    mounted: Set[str] = set()
    try:
        with open("/proc/mounts", "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    mounted.add(parts[1].replace("\\040", " "))
    except OSError:
        pass
    return mounted

def _cleanup_stale_usb_mounts():
    """Unmounts and removes orphaned /media/usb_* directories whose device disappeared."""
    if sys.platform.startswith("win"):
        return
    media_dir = Path("/media")
    if not media_dir.exists():
        return
    now = time.time()
    mounted_paths: Optional[Set[str]] = None
    try:
        for entry in media_dir.iterdir():
            if entry.is_dir() and entry.name.startswith("usb_"):
                dev_name = entry.name[len("usb_"):]
                dev_path = Path(f"/dev/{dev_name}")
                entry_str = str(entry)
                if dev_path.exists():
                    _STALE_CLEANUP_COOLDOWN.pop(entry_str, None)
                    continue
                if now < _STALE_CLEANUP_COOLDOWN.get(entry_str, 0.0):
                    continue
                try:
                    if mounted_paths is None:
                        mounted_paths = _get_mounted_paths()
                    if entry_str in mounted_paths:
                        subprocess.run(["sudo", "-n", "umount", "-l", entry_str], capture_output=True, timeout=3)
                    removed = False
                    try:
                        entry.rmdir()
                        removed = True
                    except OSError:
                        res = subprocess.run(["sudo", "-n", "rmdir", entry_str], capture_output=True, timeout=3)
                        if res.returncode == 0 or not entry.exists():
                            removed = True
                    if removed:
                        _STALE_CLEANUP_COOLDOWN.pop(entry_str, None)
                    else:
                        _STALE_CLEANUP_COOLDOWN[entry_str] = now + _STALE_CLEANUP_COOLDOWN_SEC
                except Exception:
                    _STALE_CLEANUP_COOLDOWN[entry_str] = now + _STALE_CLEANUP_COOLDOWN_SEC
    except Exception:
        pass

def auto_mount_linux_usb():
    """
    On headless Linux servers (where USB drives aren't auto-mounted by a GUI),
    scans for unmounted removable/USB block devices (via lsblk + fallback glob)
    and mounts them to /media/usb_<dev>.
    """
    if sys.platform.startswith("win"):
        return

    _cleanup_stale_usb_mounts()

    candidate_devs: List[str] = []
    lsblk_ok = False
    # 1. Primary detection via lsblk: catches /dev/sda1 (when boot is NVMe), partitions, and raw superfloppy /dev/sdX
    try:
        res = subprocess.run(
            ["lsblk", "-b", "-J", "-o", "NAME,RM,TYPE,MOUNTPOINT,FSTYPE,TRAN,SIZE"],
            capture_output=True, text=True, timeout=5
        )
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
            lsblk_ok = True
            def _collect(nodes, parent_is_usb=False):
                for node in nodes or []:
                    name = node.get("NAME") or node.get("name")
                    rm = str(node.get("RM") if "RM" in node else node.get("rm", "")).lower() in ("1", "true")
                    tran = (node.get("TRAN") or node.get("tran") or "").lower()
                    ntype = (node.get("TYPE") or node.get("type") or "").lower()
                    mp = node.get("MOUNTPOINT") or node.get("mountpoint")
                    fstype = (node.get("FSTYPE") or node.get("fstype") or "").lower()
                    raw_size = node.get("SIZE") if "SIZE" in node else node.get("size")
                    try:
                        size_bytes = int(raw_size) if raw_size is not None and str(raw_size).strip() != "" else 0
                    except (ValueError, TypeError):
                        size_bytes = 0
                    children = node.get("children") or []
                    is_usb = parent_is_usb or rm or (tran == "usb")
                    if children:
                        _collect(children, is_usb)
                    elif is_usb and name and not mp and ntype in ("part", "disk"):
                        if size_bytes <= 0:
                            continue
                        if ntype == "disk" and not fstype:
                            continue
                        if fstype in ("", "vfat", "fat", "fat32", "fat16", "exfat", "msdos", "ntfs"):
                            candidate_devs.append(f"/dev/{name}")
            _collect(data.get("blockdevices", []))
    except Exception:
        pass

    # 2. Fallback glob in case lsblk JSON failed
    if not lsblk_ok and not candidate_devs:
        candidate_devs = glob.glob("/dev/sd[a-z][0-9]*")

    now = time.time()
    for dev in candidate_devs:
        if now < _MOUNT_FAILURE_BACKOFF.get(dev, 0.0):
            continue
        try:
            # Skip root filesystem device just in case
            res = subprocess.run(["findmnt", "-n", "-o", "TARGET", dev], capture_output=True, text=True, timeout=3)
            if res.stdout.strip():
                _MOUNT_FAILURE_BACKOFF.pop(dev, None)
                continue  # Already mounted

            # Try to auto-mount to /media/usb_<partition_name> with full permissions & Hebrew UTF-8 support
            mount_point = Path(f"/media/usb_{Path(dev).name}")
            subprocess.run(["sudo", "-n", "mkdir", "-p", str(mount_point)], capture_output=True, text=True, timeout=3)
            mnt_res = subprocess.run(
                ["sudo", "-n", "mount", "-o", "umask=000,iocharset=utf8,codepage=862", dev, str(mount_point)],
                capture_output=True, text=True, timeout=5
            )
            if mnt_res.returncode != 0:
                # Retry without codepage (e.g. exFAT / NTFS)
                mnt_res = subprocess.run(
                    ["sudo", "-n", "mount", "-o", "umask=000", dev, str(mount_point)],
                    capture_output=True, text=True, timeout=5
                )
            if mnt_res.returncode == 0:
                _MOUNT_FAILURE_BACKOFF.pop(dev, None)
            else:
                _MOUNT_FAILURE_BACKOFF[dev] = time.time() + _MOUNT_FAILURE_BACKOFF_SEC
        except Exception:
            _MOUNT_FAILURE_BACKOFF[dev] = time.time() + _MOUNT_FAILURE_BACKOFF_SEC

def get_removable_mounts() -> List[Path]:
    """
    Detects currently mounted removable drives (USB sticks, digital recorders, SD cards).
    Works across Linux and Windows.
    """
    removable_paths = []
    if not psutil:
        return removable_paths

    # On Linux, try auto-mounting plugged-in USB partitions first
    auto_mount_linux_usb()

    partitions = psutil.disk_partitions(all=False)
    for p in partitions:
        mount = p.mountpoint
        opts = p.opts.lower()
        fstype = p.fstype.lower()

        # Windows detection: 'removable' option or FAT/FAT32/exFAT drives
        if sys.platform.startswith("win"):
            if "removable" in opts or "cdrom" not in opts and fstype in ("fat", "fat32", "exfat"):
                removable_paths.append(Path(mount))
        # Linux detection: mounts in /media, /run/media or vfat/exfat (EXCLUDE network shares)
        else:
            # Never treat CIFS/SMB/NFS network shares as removable USB drives!
            if fstype in ("cifs", "smb", "smb3", "nfs") or str(mount).startswith(str(config.NETWORK_MOUNT_POINT)):
                continue
            if any(mount.startswith(prefix) for prefix in ("/media", "/run/media")):
                removable_paths.append(Path(mount))
            elif "removable" in opts or fstype in ("vfat", "fat", "exfat", "msdos"):
                removable_paths.append(Path(mount))

    return removable_paths


def verify_audio_integrity(filepath: Path, expected_size: int, expected_ext: Optional[str] = None) -> bool:
    """
    Verifies that the transferred audio file is intact and not corrupted:
    1. File exists and size matches expected_size exactly.
    2. File is not 0 bytes.
    3. Magic bytes / header check for audio format.
    4. Mutagen check if mutagen is installed.
    """
    if not filepath.exists():
        return False

    try:
        actual_size = filepath.stat().st_size
        if actual_size <= 0 or actual_size != expected_size:
            return False

        with open(filepath, "rb") as f:
            header = f.read(16)

        if len(header) < 4:
            return False

        ext = (expected_ext if expected_ext else filepath.suffix).lower()
        if ext == ".mp3":
            # MP3 files start with ID3 tag or 0xFF sync frame
            if not (header.startswith(b"ID3") or header[0] == 0xFF):
                with open(filepath, "rb") as f:
                    chunk = f.read(1024)
                if b"ID3" not in chunk and b"\xff\xfb" not in chunk and b"\xff\xf3" not in chunk:
                    return False
        elif ext == ".wav":
            if not (header.startswith(b"RIFF") and b"WAVE" in header):
                return False

        try:
            import mutagen
            audio = mutagen.File(str(filepath))
            if audio is not None and getattr(audio, "info", None) is not None:
                if getattr(audio.info, "length", 0) <= 0:
                    return False
        except Exception:
            pass

        return True
    except Exception:
        return False

def get_drive_label(drive_path: Path) -> str:
    """
    Detects the custom name/label of a USB recorder drive.
    Checks:
    1. Root identification files on the USB drive (e.g. 'recorder.txt', 'id.txt', 'מקלט 4.txt', etc.)
    2. Linux filesystem volume label (via findmnt, lsblk, blkid, or /dev/disk/by-label)
    3. Windows filesystem volume label
    4. Mount point directory name
    Normalizes names like 'RECORDER_4', 'MIKLET 4', '4' -> 'מקלט 4'.
    Returns cleaned label (e.g. 'מקלט 4') or fallback 'מקלט שמע'.
    """
    from web import storage

    # 1. Check for identifier files on the root of the USB drive
    try:
        if drive_path.exists() and drive_path.is_dir():
            # First check content of standard id files (e.g. recorder.txt)
            for id_filename in ["recorder.txt", "id.txt", "name.txt", "label.txt", "מקלט.txt", "device.txt"]:
                id_file = drive_path / id_filename
                if id_file.exists() and id_file.is_file():
                    try:
                        content = id_file.read_text(encoding="utf-8", errors="ignore").strip()
                        if not content:
                            content = id_file.read_text(encoding="cp1255", errors="ignore").strip()
                        if content:
                            first_line = content.splitlines()[0].strip()
                            normalized = storage.normalize_recorder_label(first_line)
                            if normalized:
                                return normalized
                    except Exception:
                        pass

            # Then check explicit recorder identifier filenames like 'מקלט 4.txt', 'recorder_4.ini'
            aliases = storage.get_recorder_aliases()
            for item in drive_path.iterdir():
                if item.is_file():
                    name_lower = item.name.lower()
                    if name_lower.endswith((".txt", ".ini", ".id")):
                        base_stem = item.stem.strip()
                        is_explicit_id = (
                            "מקלט" in base_stem
                            or base_stem in aliases
                            or bool(re.fullmatch(r'(?:recorder|miklet|mekalet|rec|dok|usb)[\s_-]*(?:[0-9]+|[a-zA-Z]|[א-ת])', base_stem, re.IGNORECASE))
                            or bool(re.fullmatch(r'0*[1-9][0-9]*', base_stem))
                        )
                        if is_explicit_id:
                            normalized = storage.normalize_recorder_label(base_stem)
                            if normalized:
                                return normalized
    except Exception:
        pass

    # 2. Linux volume label check
    if not sys.platform.startswith("win"):
        try:
            dev_res = subprocess.run(["findmnt", "-n", "-o", "SOURCE", str(drive_path)], capture_output=True, text=True, timeout=2)
            dev_source = dev_res.stdout.strip()
            if dev_source and dev_source.startswith("/dev/"):
                lbl_res = subprocess.run(["lsblk", "-no", "LABEL", dev_source], capture_output=True, text=True, timeout=2)
                raw_lbl = lbl_res.stdout.strip()
                if raw_lbl:
                    normalized = storage.normalize_recorder_label(raw_lbl)
                    if normalized:
                        return normalized

                blkid_res = subprocess.run(["blkid", "-s", "LABEL", "-o", "value", dev_source], capture_output=True, text=True, timeout=2)
                raw_blkid = blkid_res.stdout.strip()
                if raw_blkid:
                    normalized = storage.normalize_recorder_label(raw_blkid)
                    if normalized:
                        return normalized

            by_label_dir = Path("/dev/disk/by-label")
            if by_label_dir.exists() and dev_source:
                for link in by_label_dir.iterdir():
                    try:
                        if link.resolve() == Path(dev_source).resolve():
                            normalized = storage.normalize_recorder_label(link.name)
                            if normalized:
                                return normalized
                    except Exception:
                        pass
        except Exception:
            pass

    # 3. Windows volume label check
    if sys.platform.startswith("win"):
        try:
            drive_letter = str(drive_path)[:2]
            if drive_letter.endswith(":"):
                vol_res = subprocess.run(["cmd", "/c", f"vol {drive_letter}"], capture_output=True, text=True, timeout=2)
                for line in vol_res.stdout.splitlines():
                    if "Volume in drive" in line and "is" in line:
                        raw = line.split("is")[-1].strip()
                        normalized = storage.normalize_recorder_label(raw)
                        if normalized:
                            return normalized
        except Exception:
            pass

    # 4. Check mount point name itself (skip auto-generated Linux /media/usb_sdX1 names)
    mount_name = drive_path.name
    if not re.fullmatch(r'usb_sd[a-z][0-9]*', mount_name, re.IGNORECASE):
        normalized_mount = storage.normalize_recorder_label(mount_name)
        if normalized_mount:
            return normalized_mount

    # 5. Linux USB drive partition number/letter mapping (e.g. sdb1 -> מקלט 1, sdc1 -> מקלט 2, sdd1 -> מקלט 3, sde1 -> מקלט 4)
    try:
        mount_str = str(drive_path).lower()
        m_part = re.search(r'sd([b-z])([1-9])?', mount_str)
        if m_part:
            letter = m_part.group(1)
            num = ord(letter) - ord('b') + 1
            if 1 <= num <= 9:
                return f"מקלט {num}"
    except Exception:
        pass

    return "מקלט 1"

def copy_and_verify_from_usb(
    source_file: Path,
    target_dir: Path = config.INCOMING_DIR,
    delete_source: bool = config.USB_DELETE_AFTER_INGEST,
    target_name: Optional[str] = None,
    recorder_name: Optional[str] = None
) -> Optional[Path]:
    """
    Safely copies an audio file from a USB device into target_dir using atomic staging:
    1. Obtains expected source size.
    2. Copies to an isolated hidden temporary file (.part_*.part).
    3. If USB is disconnected or transfer is interrupted, immediately deletes the temporary file.
    4. Verifies byte-exact size and audio header integrity.
    5. Atomically renames temporary file to final target (os.replace).
    6. Only upon 100% verified transfer, deletes the original file from the USB recorder.
    """
    if not source_file.exists():
        return None

    try:
        source_stat = source_file.stat()
        expected_size = source_stat.st_size
        source_mtime = source_stat.st_mtime
        source_atime = source_stat.st_atime
    except (OSError, FileNotFoundError):
        print(f"[USB Ingest] Could not read source file (device disconnected?): {source_file}")
        return None

    if expected_size <= 0:
        print(f"[USB Ingest] Skipping empty 0-byte file: {source_file.name}")
        return None

    # Extract true recording datetime directly from the source recorder file before copying
    rec_timestamp = source_mtime
    try:
        from core.hebrew_date import extract_recording_datetime
        rec_dt = extract_recording_datetime(source_file, stat_obj=source_stat)
        if rec_dt:
            rec_timestamp = rec_dt.timestamp()
    except Exception:
        pass

    filename = target_name if target_name else source_file.name

    # Check if this exact file was already fully ingested in target_dir or needs_review
    source_hash: Optional[str] = None
    target_candidate = target_dir / filename
    if target_candidate.exists() and target_candidate.stat().st_size == expected_size:
        try:
            source_hash = calculate_sha256(str(source_file))
            target_hash = calculate_sha256(str(target_candidate))
        except OSError:
            source_hash = None
            target_hash = None
        if source_hash and target_hash and source_hash == target_hash:
            print(f"[USB Ingest] File {filename} already fully ingested (size {expected_size} & SHA-256 match). Skipping duplicate.")
            if delete_source:
                try:
                    source_file.unlink()
                except Exception:
                    try:
                        subprocess.run(["sudo", "-n", "rm", "-f", str(source_file)], capture_output=True, text=True)
                    except Exception:
                        pass
            return target_candidate
        print(f"[USB Ingest] Same name & size for {filename} but SHA-256 differs; preserving both files.")

    unique_target = get_unique_filepath(target_dir, filename)
    
    # Temporary staging path in the same directory (enables atomic os.replace)
    temp_target = target_dir / f".part_{int(time.time()*1000)}_{unique_target.name}.part"
    temp_target.parent.mkdir(parents=True, exist_ok=True)

    print(f"[USB Ingest] Copying {source_file.name} ({round(expected_size / (1024*1024), 2)} MB) -> Staging...")

    copy_successful = False
    try:
        # Perform chunked copy to detect disconnections cleanly and promptly
        with open(source_file, "rb") as fsrc, open(temp_target, "wb") as fdst:
            while True:
                chunk = fsrc.read(1024 * 1024)  # 1MB buffer for fast USB transfer
                if not chunk:
                    break
                fdst.write(chunk)
            fdst.flush()
            os.fsync(fdst.fileno())

        # Copy metadata timestamps
        try:
            shutil.copystat(str(source_file), str(temp_target))
        except (OSError, Exception):
            pass

        # Verification Phase: Check exact size, audio validity, and SHA-256 checksum
        if not verify_audio_integrity(temp_target, expected_size, expected_ext=unique_target.suffix):
            actual_size = temp_target.stat().st_size if temp_target.exists() else 0
            raise IOError(f"Integrity check failed! Expected {expected_size} bytes, got {actual_size} bytes.")

        if source_hash is None:
            source_hash = calculate_sha256(str(source_file))
        temp_hash = calculate_sha256(str(temp_target))
        if source_hash != temp_hash:
            raise IOError(f"SHA-256 mismatch! Source {source_hash[:12]} != Copied {temp_hash[:12]}")

        # Atomic Promotion: Move temp file to final destination
        os.replace(str(temp_target), str(unique_target))
        copy_successful = True
        print(f"[USB Ingest] ✓ 100% Verified on disk: {unique_target.name}")

        # Store recorder source mapping and embed in ID3
        if recorder_name:
            try:
                from web import storage
                storage.set_recorder_source(unique_target.name, recorder_name)
            except Exception:
                pass
            if unique_target.suffix.lower() == ".mp3":
                try:
                    from mutagen.mp3 import MP3
                    from mutagen.id3 import TXXX
                    audio = MP3(str(unique_target))
                    if audio.tags is None:
                        audio.add_tags()
                    audio.tags.add(TXXX(encoding=3, desc="recorder", text=[recorder_name]))
                    audio.save()
                except Exception:
                    pass

        # Always preserve and restore the true recording timestamp on the ingested target file
        try:
            os.utime(str(unique_target), (source_atime, rec_timestamp))
        except Exception:
            pass

        # Delete source ONLY after verified copy
        if delete_source:
            try:
                source_file.unlink()
                print(f"[USB Ingest] ✓ Cleared from recorder: {source_file.name}")
            except Exception:
                try:
                    subprocess.run(["sudo", "-n", "rm", "-f", str(source_file)], capture_output=True, text=True)
                    print(f"[USB Ingest] ✓ Cleared via sudo rm: {source_file.name}")
                except Exception as del_err:
                    print(f"[USB Ingest] Note: Could not delete from recorder ({del_err}). Original kept on USB.")

        return unique_target

    except (OSError, IOError, Exception) as e:
        print(f"[USB Ingest] ✗ Interrupted or failed during copy of {source_file.name}: {e}")
        return None

    finally:
        # Rollback: Clean up any leftover temporary staging file if copy was not 100% successful
        if not copy_successful and temp_target.exists():
            try:
                temp_target.unlink(missing_ok=True)
                print(f"[USB Ingest] 🧹 Rollback: Cleaned up incomplete temporary file ({temp_target.name})")
            except Exception:
                pass

def scan_and_ingest_path(
    drive_path: Path,
    target_dir: Path = config.INCOMING_DIR,
    delete_source: bool = config.USB_DELETE_AFTER_INGEST,
    recorder_name: Optional[str] = None
) -> List[Path]:
    """
    Scans a given directory or USB drive recursively for audio recordings and ingests them.
    Automatically detects the recorder's specific name (e.g. 'מקלט 4') and attaches it to all files.
    """
    ingested_files = []
    try:
        if not drive_path.exists():
            print(f"[USB Ingest] Path does not exist: {drive_path}")
            return ingested_files
    except OSError as e:
        print(f"[USB Ingest] Drive not ready ({drive_path}): {e}")
        return ingested_files

    rec_label = recorder_name or get_drive_label(drive_path)
    print(f"\n[USB Ingest] Scanning drive/folder: {drive_path} (🎙️ {rec_label})...")
    try:
        for root, _, files in os.walk(drive_path, onerror=lambda err: print(f"[USB Ingest] Walk warning: {err}")):
            for file in files:
                try:
                    ext = Path(file).suffix.lower()
                    if ext in config.USB_AUDIO_EXTENSIONS:
                        file_path = Path(root) / file
                        # Skip hidden/system files
                        if file.startswith("."):
                            continue

                        clean_name = decode_hebrew_filename(file)
                        res = copy_and_verify_from_usb(
                            file_path,
                            target_dir,
                            delete_source,
                            target_name=clean_name,
                            recorder_name=rec_label
                        )
                        if res:
                            ingested_files.append(res)
                except Exception as file_err:
                    print(f"[USB Ingest] Error handling {file}: {file_err}")
    except Exception as walk_err:
        print(f"[USB Ingest] Drive scan interrupted ({drive_path}): {walk_err}")

    if ingested_files and delete_source and not sys.platform.startswith("win"):
        sync_fn = getattr(os, "sync", None)
        if callable(sync_fn):
            try:
                sync_fn()
            except OSError:
                pass

    print(f"[USB Ingest] Ingestion complete: {len(ingested_files)} file(s) ingested from {drive_path.name} ({rec_label}).")
    return ingested_files

def _drive_has_audio(drive_path: Path) -> bool:
    """Quickly checks if any supported non-hidden audio file remains on a connected USB drive."""
    try:
        for root, _, files in os.walk(drive_path):
            for file in files:
                if not file.startswith(".") and Path(file).suffix.lower() in config.USB_AUDIO_EXTENSIONS:
                    return True
    except Exception:
        pass
    return False

def start_usb_daemon(
    poll_interval: float = config.USB_POLL_INTERVAL_SEC,
    delete_source: bool = config.USB_DELETE_AFTER_INGEST
) -> None:
    """
    Continuous background daemon monitoring for USB insertions.
    Never exits on transient device/IO errors and periodically retries drives that still have files.
    """
    print("=" * 60)
    print("[*] USB Ingestion Daemon is ACTIVE")
    print(f"[*] Target Directory: {config.INCOMING_DIR}")
    print(f"[*] Delete from recorder after copy: {delete_source}")
    print(f"[*] Polling interval: {poll_interval}s. Press Ctrl+C to stop.")
    print("=" * 60)

    known_drives: Set[Path] = set()
    last_scan_ts: Dict[Path, float] = {}
    rescan_interval = 30.0  # Retry still-connected drives with remaining files every 30s

    try:
        while True:
            try:
                current_drives = set(get_removable_mounts())
                now = time.time()

                # Remove unplugged drives from tracking
                for removed in list(last_scan_ts.keys()):
                    if removed not in current_drives:
                        last_scan_ts.pop(removed, None)

                # Newly plugged drives
                new_drives = current_drives - known_drives
                for drive in new_drives:
                    try:
                        print(f"\n[USB Ingest] 🔌 New USB Device detected: {drive}")
                        # Wait briefly for drive filesystem to settle
                        time.sleep(1.5)
                        scan_and_ingest_path(drive, delete_source=delete_source)
                        last_scan_ts[drive] = time.time()
                    except Exception as e:
                        print(f"[USB Ingest] Error scanning new drive {drive}: {e}")
                        last_scan_ts[drive] = time.time()

                # Retry connected drives if files were missed/busy during initial plug-in
                for drive in current_drives & known_drives:
                    if (now - last_scan_ts.get(drive, 0.0)) >= rescan_interval:
                        last_scan_ts[drive] = now
                        if _drive_has_audio(drive):
                            try:
                                print(f"\n[USB Ingest] 🔁 Retrying remaining files on {drive}...")
                                scan_and_ingest_path(drive, delete_source=delete_source)
                            except Exception as e:
                                print(f"[USB Ingest] Retry error on {drive}: {e}")

                known_drives = current_drives
            except KeyboardInterrupt:
                raise
            except Exception as loop_err:
                print(f"[USB Ingest] Loop error recovered: {loop_err}")

            time.sleep(poll_interval)
    except KeyboardInterrupt:
        print("\n[USB Ingest] Daemon stopped by user.")
