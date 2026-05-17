#!/usr/bin/env python3
"""
Bluetooth hardware setup for Kindle.

Ensures the BT kernel module is loaded and any process holding the HCI
device is evicted before opening the transport.

Auto-detects kernel version and module paths. Override via config.ini:

    [bluetooth]
    module_patterns = wmt_cdev_bt.ko, bt_drv.ko
    settle_time = 0.5

"""

import glob
import os
import subprocess
import time

from bcm_firmware import download_firmware, prepare_chip_hardware
from kindle_detect import detect_kindle
from logging_utils import log

# Known BT kernel module patterns across Kindle versions
DEFAULT_MODULE_PATTERNS = [
    'wmt_cdev_bt.ko',   # MediaTek (PW4/5, Kindle 10/11, Scribe)
    'bt_drv.ko',         # Older Freescale/NXP Kindles
]


def _run(cmd, **kwargs):
    """Run a command silently, return success."""
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=10, **kwargs)
        return r.returncode == 0
    except Exception:
        return False


def _find_bt_module(patterns=None):
    """Find the BT kernel module path for the running kernel.

    Returns:
        Module path string, or None if not found.
    """
    patterns = patterns or DEFAULT_MODULE_PATTERNS

    try:
        uname = os.uname().release
    except Exception:
        return None

    base = f'/lib/modules/{uname}/extra'

    for pattern in patterns:
        matches = glob.glob(f'{base}/{pattern}')
        if matches:
            return matches[0]
        # Also check subdirectories
        matches = glob.glob(f'{base}/**/{pattern}', recursive=True)
        if matches:
            return matches[0]

    return None


def _is_module_loaded(module_path):
    """Check if a kernel module is already loaded."""
    mod_name = os.path.basename(module_path).replace('.ko', '')
    try:
        with open('/proc/modules', 'r') as f:
            for line in f:
                if line.split()[0] == mod_name:
                    return True
    except Exception:
        pass
    return False


def _free_device(device_path):
    """Kill whatever userspace process is holding the BT device.

    Uses fuser(1), which queries the kernel for open file descriptors
    on the device. This avoids hardcoding Amazon's process names
    (bluetoothd, acsbtfd, btif_rxd, etc.) which differ across
    firmwares. Kernel threads don't appear in fuser output, which is
    correct since they can't be killed from userspace anyway.

    Returns:
        True if fuser ran (regardless of whether anything was killed).
    """
    try:
        r = subprocess.run(['fuser', '-k', device_path],
                           capture_output=True, timeout=5)
        if r.returncode == 0:
            holders = r.stderr.decode(errors='replace').strip()
            log.info(f"Evicted holders of {device_path}: {holders}")
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        log.warning(f"fuser unavailable or timed out: {e}")
        return False


def _is_device_free(device_path):
    """Check if the BT device can be opened."""
    try:
        fd = os.open(device_path, os.O_RDWR | os.O_NONBLOCK)
        os.close(fd)
        return True
    except OSError:
        return False


def _extract_device_path(transport_spec):
    """Extract the device path from a Bumble transport spec string."""
    if not transport_spec:
        return None
    if transport_spec.startswith('file:'):
        return transport_spec[5:]
    if transport_spec.startswith('serial:'):
        spec = transport_spec[7:]
        return spec.split(',')[0]
    return None


def prepare_bt(transport_spec=None, module_patterns=None, settle_time=0.5):
    """Prepare Bluetooth hardware for use.

    For MediaTek Kindles (11th gen+):
      1. Load BT kernel module if needed
      2. Evict processes holding /dev/stpbt (via fuser)
      3. Verify /dev/stpbt is accessible

    For Broadcom Kindles (8th-10th gen):
      1. Evict BSA processes holding the UART (via fuser)
      2. Download .hcd firmware to chip over UART
      3. Verify UART is accessible

    Args:
        transport_spec: Transport string (e.g. 'file:/dev/stpbt',
                       'serial:/dev/ttymxc2,115200').
        module_patterns: List of module filename patterns to search for.
        settle_time: Seconds to wait after evicting holders.

    Returns:
        True if BT device is ready.
    """
    kindle = detect_kindle()

    device_path = _extract_device_path(transport_spec) or '/dev/stpbt'
    if kindle and not transport_spec:
        device_path = kindle.device_path

    if module_patterns is None and kindle and kindle.kernel_module:
        module_patterns = [kindle.kernel_module]

    log.info("Preparing Bluetooth hardware...")

    if kindle and kindle.firmware_dir:
        return _prepare_brcm(kindle, settle_time)

    return _prepare_standard(device_path, module_patterns, settle_time)


def _prepare_brcm(kindle, settle_time):
    """Prepare Broadcom BCM4343 hardware."""
    device_path = kindle.device_path

    log.info(f"Freeing {device_path} from BSA...")
    if _free_device(device_path) and settle_time > 0:
        time.sleep(settle_time)

    if not os.path.exists(device_path):
        log.error(f"{device_path} does not exist")
        return False

    if not prepare_chip_hardware():
        log.error("BCM chip hardware bring-up failed")
        return False

    if not download_firmware(
        device_path,
        kindle.firmware_dir,
        kindle.baud_rate or 115200,
        kindle.flow_control,
    ):
        log.error("BCM firmware download failed")
        return False

    log.info(f"{device_path} ready (BCM firmware loaded)")
    return True


def _prepare_standard(device_path, module_patterns, settle_time):
    """Prepare standard (MediaTek) hardware."""
    module_path = _find_bt_module(module_patterns)
    if module_path:
        if _is_module_loaded(module_path):
            log.info(f"BT module already loaded: {os.path.basename(module_path)}")
        else:
            log.info(f"Loading BT module: {module_path}")
            if _run(['/sbin/insmod', module_path]):
                log.info("BT module loaded")
                time.sleep(0.5)
            else:
                log.warning(f"Failed to load {module_path} (may need root)")
    else:
        log.info("No BT kernel module found (may already be built-in)")

    if not os.path.exists(device_path):
        log.warning(f"{device_path} does not exist")
        return False

    if _is_device_free(device_path):
        log.info(f"{device_path} is available")
        return True

    log.info(f"{device_path} is busy, evicting holder...")
    if _free_device(device_path) and settle_time > 0:
        time.sleep(settle_time)

    if _is_device_free(device_path):
        log.info(f"{device_path} is now available")
        return True

    log.warning(f"{device_path} still busy, waiting 2s...")
    time.sleep(2.0)

    if _is_device_free(device_path):
        log.info(f"{device_path} is now available")
        return True

    log.warning(f"{device_path} still busy after cleanup")
    return False
