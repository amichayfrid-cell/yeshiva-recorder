import os
import time
import threading
from datetime import datetime
from pathlib import Path
from typing import List, Optional

import config
from core.hebrew_date import (
    get_hebrew_date_str, 
    extract_recording_datetime, 
    extract_hebrew_date_from_filename
)
from core.file_manager import (
    safe_move,
    get_unique_filepath,
    record_history,
    apply_id3_tags,
    cleanup_temp_files
)
from core.usb_ingest import start_usb_daemon

SUPPORTED_EXTENSIONS = config.USB_AUDIO_EXTENSIONS

def is_file_ready(filepath: Path, wait_seconds: float = 1.0) -> bool:
    """
    Checks if a file has finished being copied/written by comparing its size over time.
    Strictly ignores hidden files and temporary .part files.
    """
    if filepath.name.startswith(".") or filepath.name.endswith(".part"):
        return False
    try:
        size1 = filepath.stat().st_size
        if size1 <= 0:
            return False
        time.sleep(wait_seconds)
        size2 = filepath.stat().st_size
        return size1 == size2 and size1 > 0
    except OSError:
        return False

def get_file_timestamp(filepath: Path) -> datetime:
    """
    Extracts the original file creation/modification datetime.
    Uses multi-tier detection: metadata, filename pattern, and preserved file stat.
    """
    return extract_recording_datetime(filepath)

def generate_timestamp_filename(file_dt: datetime, original_extension: str = ".mp3", hebrew_date: Optional[str] = None) -> str:
    """
    Generates filename strictly in Hebrew date + time format without Gregorian date.
    Format: '(תאריך עברי) HH.MM.ext'
    Example: '(ח חשוון תשפו) 19.30.mp3'
    Uses period (.) separator between two-digit hour and minute to ensure valid Windows/SMB filenames
    and prevent RTL reversal (never flips to 30_19).
    """
    time_str = file_dt.strftime("%H.%M")
    heb = hebrew_date or get_hebrew_date_str(file_dt)
    return f"({heb}) {time_str}{original_extension}"

def sync_local_staging_to_network() -> None:
    """
    If central network share is online, flushes any local staging files to the network share,
    organizing each into its respective recorder folder on the network share.
    """
    try:
        if not config.is_network_share_mounted() or not config.NETWORK_TARGET_DIR.exists():
            return
    except Exception:
        return

    staging_dir = config.LOCAL_STAGING_DIR
    if not staging_dir.exists():
        return

    from web import storage
    for root, _, files in os.walk(str(staging_dir)):
        for fname in files:
            file_path = Path(root) / fname
            if file_path.is_file() and file_path.suffix.lower() in SUPPORTED_EXTENSIONS:
                try:
                    rec_name = None
                    if Path(root).resolve() != staging_dir.resolve():
                        rec_name = Path(root).name
                    if not rec_name:
                        rec_name = storage.get_recorder_source(fname, filepath=file_path)
                    norm_rec = storage.normalize_recorder_label(rec_name) or rec_name or "מקלט 1"
                    
                    target_sub_dir = config.NETWORK_TARGET_DIR / norm_rec
                    target_sub_dir.mkdir(parents=True, exist_ok=True)
                    unique_dest = get_unique_filepath(target_sub_dir, file_path.name)
                    print(f"[Sync] Network online! Syncing {file_path.name} to {norm_rec} on central server...")
                    safe_move(str(file_path), unique_dest)
                    storage.set_recorder_source(unique_dest.name, norm_rec)
                    print(f"[Sync] ✓ Verified & transferred: {unique_dest}")
                except Exception as e:
                    print(f"[Sync] Error syncing {file_path.name} to network: {e}")

def process_single_audio_file(filepath: Path) -> Path:
    r"""
    Executes a verified, double-step pipeline on a single audio file:
    1. Extracts original recording timestamp and Hebrew date.
    2. Identifies recorder and organizes into recorder subfolder.
    3. Generates filename in format: '(תאריך עברי) שעה.דקה.mp3'.
    4. Resolves target: Network Share (\\mdserver\שיעורי שמע\שיעורי השבוע\<מקלט>) or Local Staging.
    5. Safely moves with SHA-256 integrity verification.
    6. Logs to history.
    """
    start_time = time.time()
    original_name = filepath.name
    ext = filepath.suffix.lower()
    file_dt = extract_recording_datetime(filepath)
    # Hebrew date of the recording is calculated directly from the true recording datetime (no sunset shift)
    hebrew_date_str = get_hebrew_date_str(file_dt, check_sunset=False)

    print(f"\n" + "=" * 60)
    print(f"[Pipeline] Processing file: {original_name}")
    print(f"[Pipeline] Original recording time: {file_dt.strftime('%H:%M')} ({hebrew_date_str})")

    # Check source recorder label
    recorder_source = None
    try:
        from web import storage
        recorder_source = storage.get_recorder_source(original_name, filepath=filepath)
        if recorder_source:
            norm_rec = storage.normalize_recorder_label(recorder_source)
            if norm_rec:
                recorder_source = norm_rec
    except Exception:
        pass
    if not recorder_source:
        recorder_source = "מקלט 1"
    print(f"[Pipeline] 🎙️ Recorder identified: {recorder_source}")

    # Generate filename: '(תאריך עברי) HH.MM.mp3'
    target_filename = generate_timestamp_filename(file_dt, original_extension=ext, hebrew_date=hebrew_date_str)
    base_target_dir = config.get_final_target_dir()

    # Subdivide target_dir by recorder subfolder: e.g. /mnt/yeshiva_share/שיעורי השבוע/מקלט 4/
    target_dir = base_target_dir / recorder_source
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        target_dir = base_target_dir

    unique_target_path = get_unique_filepath(target_dir, target_filename)

    is_network = (base_target_dir == config.NETWORK_TARGET_DIR)
    target_label = "🏢 Central File Server (mdserver)" if is_network else "💾 Local Staging Buffer"
    print(f"[Pipeline] Destination: {target_label} ({target_dir.name}) -> {unique_target_path.name}")

    # Embed initial ID3 tags before move
    metadata = {
        "rabbi": None,
        "topic": None,
        "status": "needs_review",
        "recorded_at": file_dt.isoformat(),
        "recorder": recorder_source
    }
    try:
        apply_id3_tags(
            filepath=filepath,
            metadata=metadata,
            hebrew_date_str=hebrew_date_str
        )
    except Exception as e:
        print(f"[Pipeline] ID3 tagging skipped: {e}")

    # Verified safe move (SHA-256 match before local delete)
    final_path = safe_move(str(filepath), unique_target_path)

    # Carry over recorder source mapping to the new renamed file
    if recorder_source:
        try:
            from web import storage
            storage.set_recorder_source(final_path.name, recorder_source)
        except Exception:
            pass
        if final_path.suffix.lower() == ".mp3":
            try:
                from mutagen.mp3 import MP3
                from mutagen.id3 import TXXX
                audio = MP3(str(final_path))
                if audio.tags is None:
                    audio.add_tags()
                audio.tags.add(TXXX(encoding=3, desc="recorder", text=[recorder_source]))
                audio.save()
            except Exception:
                pass

    # Ensure final file keeps the true recording timestamp
    try:
        ts = file_dt.timestamp()
        os.utime(str(final_path), (ts, ts))
    except Exception:
        pass

    # Record history
    duration_sec = round(time.time() - start_time, 2)
    record_history(
        original_filename=original_name,
        final_filepath=final_path,
        status="synced_to_network" if is_network else "in_local_staging",
        metadata={
            **metadata,
            "duration_sec": duration_sec,
            "destination": str(final_path)
        }
    )

    print(f"[Pipeline] ✓ 100% Verified & Moved to {target_label}: {final_path.name} ({duration_sec}s)")
    print("=" * 60)
    return final_path

def cleanup_incomplete_transfers() -> int:
    """
    Cleans up any orphaned temporary staging files (.part files) from interrupted transfers.
    """
    cleaned = 0
    for directory in [config.INCOMING_DIR, config.LOCAL_STAGING_DIR]:
        if not directory.exists():
            continue
        try:
            for item in directory.iterdir():
                if item.is_file() and (item.name.startswith(".part_") or item.name.endswith(".part")):
                    try:
                        if (time.time() - item.stat().st_mtime) > 20:
                            item.unlink(missing_ok=True)
                            cleaned += 1
                    except OSError:
                        pass
        except Exception:
            pass
    if cleaned > 0:
        print(f"[Cleanup] Removed {cleaned} orphaned temporary .part transfer file(s).")
    return cleaned

_FAILED_FILES_RETRY: dict = {}

def process_inbox() -> List[Path]:
    """
    Scans incoming/ once and processes all available audio files.
    Also syncs any offline staging files to the network share.
    Resilient per-file error handling ensures one bad file never crashes the service.
    """
    # 1. Sync any local buffer files if network is available
    try:
        sync_local_staging_to_network()
    except Exception as e:
        print(f"[Sync] Warning during staging sync: {e}")

    # 2. Process incoming files
    processed_files = []
    if not config.INCOMING_DIR.exists():
        return processed_files

    now = time.time()
    for file_path in config.INCOMING_DIR.iterdir():
        if file_path.name.startswith(".") or file_path.name.endswith(".part"):
            continue
        if file_path.is_file() and file_path.suffix.lower() in SUPPORTED_EXTENSIONS:
            retry_at = _FAILED_FILES_RETRY.get(str(file_path), 0.0)
            if now < retry_at:
                continue
            try:
                if is_file_ready(file_path):
                    res = process_single_audio_file(file_path)
                    _FAILED_FILES_RETRY.pop(str(file_path), None)
                    processed_files.append(res)
            except Exception as e:
                print(f"[Watcher Error] Failed processing {file_path.name} (will retry in 60s): {e}")
                _FAILED_FILES_RETRY[str(file_path)] = time.time() + 60.0
    return processed_files

def start_watching(poll_interval: float = 2.0) -> None:
    """
    Continuous background daemon loop monitoring incoming/ and syncing to network.
    Automatically monitors and restarts the USB daemon thread if it ever stops,
    and catches unexpected loop exceptions so the service stays alive permanently.
    """
    print("=" * 60)
    print(f"[*] Double-Verification Ingestion Watcher is ACTIVE")
    print(f"[*] Monitoring directory: {config.INCOMING_DIR}")
    print(f"[*] Central Network Target: {config.NETWORK_TARGET_DIR}")
    print(f"[*] Local Staging Buffer: {config.LOCAL_STAGING_DIR}")
    print(f"[*] Poll interval: {poll_interval}s. Press Ctrl+C to stop.")
    print("=" * 60)

    # Initial cleanup and recorder alias/folder migration sync
    cleanup_temp_files()
    cleanup_incomplete_transfers()
    try:
        from web import storage
        storage.apply_default_recorder_fixes()
    except Exception:
        pass

    # Start automatic USB ingestion daemon in background thread
    usb_thread = threading.Thread(target=start_usb_daemon, daemon=True)
    usb_thread.start()
    print("[*] USB Ingestion Daemon has been started in background.")

    try:
        while True:
            try:
                if not usb_thread.is_alive():
                    print("[Watcher] ⚠️ USB Ingestion Daemon stopped unexpectedly — restarting thread...")
                    usb_thread = threading.Thread(target=start_usb_daemon, daemon=True)
                    usb_thread.start()
                process_inbox()
            except KeyboardInterrupt:
                raise
            except Exception as e:
                print(f"[Watcher] Loop error recovered: {e}")
            time.sleep(poll_interval)
    except KeyboardInterrupt:
        print("\n[Watcher] Stopped by user.")
