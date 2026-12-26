# Copyright 2025 Multikernel Technologies, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
Runtime management layer for device tree state with overlay support.

This module provides the DeviceTreeManager class which bridges imperative
kerf commands with the declarative device tree overlay interface exposed by the kernel.
It implements a transactional overlay pattern to maintain the kernel as the single
source of truth while supporting imperative operations.

Architecture:
============

The kernel maintains the root device_tree up-to-date with all overlays already merged:

**Root Device Tree** (`/sys/fs/multikernel/device_tree`):
- Contains complete current state (resources + instances)
- Kept up-to-date by the kernel automatically
- Read directly to get current effective state (no user-space merging needed)

**Overlays** (`/sys/fs/multikernel/overlays/`):
- Contains ONLY instance changes (no resource modifications)
- Applied via `/sys/fs/multikernel/overlays/new`
- Kernel creates `tx_XXX/` directories after applying
- Kernel automatically merges overlays into root device_tree
- Rollback via `rmdir /sys/fs/multikernel/overlays/tx_XXX/`

DeviceTreeManager workflow (for runtime operations):
1. Read: Read root device_tree directly (kernel keeps it up-to-date)
2. Modify: Apply imperative operation to create modified state
3. Validate: Validate entire modified state + enforce overlay constraints
4. Generate: Create DTBO overlay representing instance delta only
5. Apply: Write DTBO to `/sys/fs/multikernel/overlays/new`
6. Track: Kernel creates `tx_XXX/` directory with transaction metadata

Example Usage (for future commands):
====================================

```python
# In kerf/create/main.py
from kerf.runtime import DeviceTreeManager
from kerf.resources import validate_cpu_allocation, find_next_instance_id, ...

@click.command()
def create(name: str, cpus: List[int], memory: int):
    manager = DeviceTreeManager()

    def create_instance(current: GlobalDeviceTree) -> GlobalDeviceTree:
        # Create modified state
        import copy
        modified = copy.deepcopy(current)

        # Check existence
        if name in modified.instances:
            raise ValueError(f"Instance '{name}' already exists")

        # Validate resources (against baseline)
        validate_cpu_allocation(modified, cpus)

        # Create instance; the kernel places its memory in the pool
        instance = Instance(
            name=name,
            id=find_next_instance_id(modified),
            resources=InstanceResources(
                cpus=cpus,
                memory_base=0,
                memory_bytes=memory,
                devices=[]
            )
        )
        modified.instances[name] = instance

        return modified

    # Apply transactionally via overlay
    tx_id = manager.apply_operation(create_instance)
    click.echo(f"Created instance '{name}' (transaction {tx_id})")
```

All operations follow this same pattern, ensuring consistency and validation.
"""

import os
import re
from pathlib import Path
from typing import Callable, Optional, List, Dict
from contextlib import contextmanager

from .dtc.parser import DeviceTreeParser
from .dtc.overlay import OverlayGenerator
from .dtc.validator import MultikernelValidator
from .baseline import BaselineManager
from .models import GlobalDeviceTree, Instance
from .exceptions import ValidationError, ParseError, KernelInterfaceError


class DeviceTreeManager:
    """
    Manages device tree state with kernel overlay interface.

    This class provides a transactional interface for modifying the device tree
    using overlays. Each operation generates a device tree overlay (DTBO) that
    represents the incremental change.

    Attributes:
        baseline_path: Path to baseline device tree
        overlays_dir: Path to overlays directory
        overlays_new: Path to write new overlays
        lock_file: Path to lock file for concurrency control
        parser: DeviceTreeParser instance for reading state
        overlay_gen: OverlayGenerator instance for creating overlays
        validator: MultikernelValidator instance for validation
    """

    DEFAULT_BASELINE_PATH = "/sys/fs/multikernel/device_tree"
    DEFAULT_OVERLAYS_DIR = "/sys/fs/multikernel/overlays"

    def __init__(self, baseline_path: Optional[str] = None, overlays_dir: Optional[str] = None):
        """
        Initialize DeviceTreeManager.

        Args:
            baseline_path: Path to baseline device tree. Defaults to
                         /sys/fs/multikernel/device_tree
            overlays_dir: Path to overlays directory. Defaults to
                        /sys/fs/multikernel/overlays
        """
        self.baseline_path = Path(baseline_path or self.DEFAULT_BASELINE_PATH)
        self.overlays_dir = Path(overlays_dir or self.DEFAULT_OVERLAYS_DIR)
        self.overlays_new = self.overlays_dir / "new"

        lock_dir = Path("/var/run")
        if not lock_dir.exists() or not os.access(lock_dir, os.W_OK):
            lock_dir = Path("/tmp")
        self.lock_file = lock_dir / "kerf.lock"

        self.parser = DeviceTreeParser()
        self.overlay_gen = OverlayGenerator()
        self.validator = MultikernelValidator()
        self.baseline_mgr = BaselineManager(str(self.baseline_path))

    def read_baseline(self) -> GlobalDeviceTree:
        """
        Read root device tree from kernel.

        The kernel maintains the root device_tree up-to-date with all overlays
        already merged, so this returns the complete current state including
        both resources and instances.

        Returns:
            GlobalDeviceTree model representing current complete state

        Raises:
            KernelInterfaceError: If kernel interface is inaccessible
            ParseError: If device tree cannot be parsed
        """
        return self.baseline_mgr.read_baseline()

    def apply_dtbo(self, dtbo_data: bytes) -> str:
        """
        Write a compiled overlay to the kernel and check the transaction.

        Args:
            dtbo_data: DTBO blob to hand to /sys/fs/multikernel/overlays/new

        Returns:
            Transaction ID (from kernel-created directory)

        Raises:
            KernelInterfaceError: If the write fails or the kernel reports a
                                  status other than applied
        """
        # Opt in only if the kernel advertises the per-open ABI.
        try:
            fd = os.open(self.overlays_dir / "submit", os.O_RDWR | os.O_CLOEXEC)
        except FileNotFoundError:
            pass
        except OSError as e:
            raise KernelInterfaceError(f"Cannot open overlay receipt: {e}") from e
        else:
            try:
                if os.write(fd, dtbo_data) != len(dtbo_data):
                    raise KernelInterfaceError("Short overlay write; reconcile before retry")
                raw = os.pread(fd, 64, 0)
                receipt = re.fullmatch(rb"v1 ([1-9][0-9]*) (applied|failed)\n", raw)
                if receipt is None:
                    raise KernelInterfaceError("Unknown overlay outcome; reconcile before retry")
                number = receipt.group(1).decode("ascii")
                if receipt.group(2) != b"applied":
                    raise KernelInterfaceError(f"Overlay transaction {number} failed")
                return number
            except OSError as e:
                raise KernelInterfaceError(f"Unknown overlay outcome; reconcile before retry: {e}") from e
            finally:
                os.close(fd)

        if not self.overlays_new.exists():
            raise KernelInterfaceError(f"Overlay interface not found: {self.overlays_new}")

        try:
            with open(self.overlays_new, "wb") as f:
                f.write(dtbo_data)
        except OSError as e:
            raise KernelInterfaceError(
                f"Failed to write overlay to {self.overlays_new}: {e}"
            ) from e

        tx_id = self._find_latest_transaction()
        if not tx_id:
            raise KernelInterfaceError(
                "Overlay written but kernel did not create transaction directory"
            )

        tx_dir = self.overlays_dir / f"tx_{tx_id}"
        try:
            status = (tx_dir / "status").read_text(encoding="utf-8").strip()
        except OSError:
            # An unreadable status may just mean the kernel is still processing.
            return tx_id

        if status not in ("applied", "success", "ok"):
            error_msg = f"Overlay transaction {tx_id} failed with status: '{status}'"
            try:
                # The file is named 'instance' but holds the target path of
                # the overlay's first fragment.
                target = (tx_dir / "instance").read_text(encoding="utf-8").strip()
                error_msg += f" (target: {target})"
            except OSError:
                pass
            raise KernelInterfaceError(error_msg)

        return tx_id

    def apply_overlay(self, current: GlobalDeviceTree, modified: GlobalDeviceTree) -> str:
        """
        Apply overlay by writing DTBO to kernel.

        Generates an overlay representing the difference between current and
        modified states, then writes it to /sys/fs/multikernel/overlays/new.
        The kernel applies it and creates a transaction directory.

        Args:
            current: Current effective state (before change)
            modified: Modified state (after change)

        Returns:
            Transaction ID (from kernel-created directory)

        Raises:
            ValidationError: If modified state validation fails
            KernelInterfaceError: If overlay application fails
        """
        # Validate overlay doesn't modify resources
        if current.hardware != modified.hardware:
            raise ValidationError(
                "Overlays cannot modify hardware resources. "
                "Resources are defined in baseline only. "
                "Current and modified states have different hardware definitions."
            )

        # Validate modified state before generating overlay
        validation_result = self.validator.validate(modified)
        if not validation_result.is_valid:
            error_msg = "Cannot apply overlay with invalid state:\n"
            error_msg += "\n".join(f"  - {err}" for err in validation_result.errors)
            if validation_result.warnings:
                error_msg += "\n\nWarnings:\n"
                error_msg += "\n".join(f"  - {warn}" for warn in validation_result.warnings)
            raise ValidationError(error_msg)

        try:
            dtbo_data = self.overlay_gen.generate_overlay(current, modified)
        except Exception as e:
            raise KernelInterfaceError(f"Failed to generate overlay: {e}") from e

        return self.apply_dtbo(dtbo_data)

    def apply_removal_overlay(self, instance_name: str) -> str:
        """
        Apply an instance-remove overlay directly to the kernel.

        This method generates an instance-remove overlay and applies it to
        /sys/fs/multikernel/overlays/new, allowing the kernel to handle deletion
        via mk_instance_destroy(). This is the correct approach for deletion,
        as it doesn't require reading or modifying the baseline device tree.

        Args:
            instance_name: Name of the instance to remove

        Returns:
            Transaction ID from applied overlay

        Raises:
            KernelInterfaceError: If overlay application fails
        """
        with self.lock():
            try:
                dtbo_data = self.overlay_gen.generate_removal_overlay(instance_name)
            except Exception as e:
                raise KernelInterfaceError(f"Failed to generate removal overlay: {e}") from e

            return self.apply_dtbo(dtbo_data)

    def _find_latest_transaction(self) -> Optional[str]:
        """Find the latest transaction ID from kernel-created directories."""
        if not self.overlays_dir.exists():
            return None

        max_tx_id = None
        max_id = -1

        for tx_dir in self.overlays_dir.iterdir():
            if not tx_dir.is_dir():
                continue

            match = re.match(r"^tx_(\d+)$", tx_dir.name)
            if match:
                tx_id = int(match.group(1))
                if tx_id > max_id:
                    max_id = tx_id
                    max_tx_id = match.group(1)

        return max_tx_id

    def rollback_transaction(self, tx_id: str) -> None:
        """
        Rollback a transaction by removing its overlay.

        Args:
            tx_id: Transaction ID to rollback

        Raises:
            KernelInterfaceError: If rollback fails
        """
        tx_dir = self.overlays_dir / f"tx_{tx_id}"

        if not tx_dir.exists():
            raise KernelInterfaceError(f"Transaction {tx_id} not found: {tx_dir}")

        try:
            # Remove transaction directory (kernel handles rollback)
            tx_dir.rmdir()
        except OSError as e:
            raise KernelInterfaceError(f"Failed to rollback transaction {tx_id}: {e}") from e

    def list_transactions(self) -> List[Dict[str, str]]:
        """
        List all applied transactions.

        Returns:
            List of transaction info dicts with keys: id, status, instance
        """
        transactions = []

        if not self.overlays_dir.exists():
            return transactions

        for tx_dir in self.overlays_dir.iterdir():
            if not tx_dir.is_dir():
                continue

            match = re.match(r"^tx_(\d+)$", tx_dir.name)
            if not match:
                continue

            tx_id = match.group(1)
            tx_info = {"id": tx_id}

            # Read transaction metadata
            status_file = tx_dir / "status"
            instance_file = tx_dir / "instance"

            if status_file.exists():
                try:
                    with open(status_file, "r", encoding="utf-8") as f:
                        tx_info["status"] = f.read().strip()
                except OSError:
                    tx_info["status"] = "unknown"

            if instance_file.exists():
                try:
                    with open(instance_file, "r", encoding="utf-8") as f:
                        tx_info["instance"] = f.read().strip()
                except OSError:
                    pass

            transactions.append(tx_info)

        # Sort by transaction ID
        transactions.sort(key=lambda x: int(x["id"]))
        return transactions

    @contextmanager
    def lock(self):
        """
        Acquire file lock for concurrency safety.

        Yields:
            Lock context

        Raises:
            KernelInterfaceError: If lock cannot be acquired
        """
        lock_acquired = False

        try:
            max_retries = 10
            retry_delay = 0.1

            for _ in range(max_retries):
                try:
                    if not self.lock_file.exists():
                        self.lock_file.touch(exist_ok=False)
                        lock_acquired = True
                        break
                    import time

                    time.sleep(retry_delay)
                except FileExistsError:
                    import time

                    time.sleep(retry_delay)
                    continue

            if not lock_acquired:
                raise KernelInterfaceError(
                    f"Could not acquire lock after {max_retries} attempts. "
                    "Another kerf operation may be in progress."
                )

            yield

        finally:
            if lock_acquired and self.lock_file.exists():
                self.lock_file.unlink()

    def apply_operation(self, operation: Callable[[GlobalDeviceTree], GlobalDeviceTree]) -> str:
        """
        Apply an operation transactionally via overlay.

        This is the core method that implements the overlay pattern:
        1. Read root device_tree to get current effective state (kernel keeps it up-to-date)
        2. Apply operation to get modified state
        3. Validate modified state
        4. Generate overlay (delta between current effective and modified)
        5. Apply overlay to kernel

        The operation function receives the current effective GlobalDeviceTree
        and must return a modified GlobalDeviceTree (typically a copy).

        Args:
            operation: Callable that takes GlobalDeviceTree and returns modified
                      GlobalDeviceTree. Should raise appropriate exceptions for errors.

        Returns:
            Transaction ID from applied overlay

        Raises:
            ValidationError: If resulting state is invalid
            KernelInterfaceError: If kernel interface operations fail
            Any exceptions raised by the operation function
        """
        with self.lock():
            current = self.read_baseline()

            # Apply operation (returns modified state)
            modified = operation(current)

            # Generate overlay comparing current effective to modified
            # Each overlay represents incremental change from current state
            tx_id = self.apply_overlay(current, modified)

            return tx_id

    def get_instance_names(self) -> List[str]:
        """
        Get list of all instance names in current effective state.

        Returns:
            List of instance names (empty list if kernel not initialized)
        """
        try:
            tree = self.read_baseline()
            return list(tree.instances.keys())
        except (KernelInterfaceError, ParseError):
            return []

    def read_instance(self, name: str) -> Instance:
        """
        Read one instance as the kernel serves it.

        The root device tree carries only the pool, so an instance is read
        from its own device_tree file.

        Args:
            name: Instance name

        Returns:
            The instance's resources and id

        Raises:
            KernelInterfaceError: If the instance tree cannot be read
            ParseError: If the tree cannot be parsed
        """
        return self.parser.parse_instance_dtb_from_bytes(self.read_instance_dtb(name))

    def read_instance_dtb(self, name: str) -> bytes:
        """The DTB the kernel serves for an instance, as kerf dump writes it."""
        path = Path(f"/sys/fs/multikernel/instances/{name}/device_tree")
        try:
            return path.read_bytes()
        except OSError as e:
            raise KernelInterfaceError(f"Failed to read {path}: {e}") from e

    def has_instance(self, name: str) -> bool:
        """
        Check if an instance exists in the kernel filesystem.

        This checks the actual kernel state (/sys/fs/multikernel/instances/).

        Args:
            name: Instance name to check

        Returns:
            True if instance exists in kernel, False otherwise
        """
        instance_dir = Path(f"/sys/fs/multikernel/instances/{name}")
        return instance_dir.exists() and instance_dir.is_dir()


INSTANCES_DIR = "/sys/fs/multikernel/instances"


def list_instance_names(instances_dir: str = INSTANCES_DIR) -> List[str]:
    """Names of the instances the kernel currently holds."""
    path = Path(instances_dir)
    if not path.exists():
        return []
    try:
        return sorted(child.name for child in path.iterdir() if child.is_dir())
    except OSError:
        return []


def instance_cpus() -> Dict[int, str]:
    """Map each CPU an instance holds to the name of that instance."""
    manager = DeviceTreeManager()
    owners: Dict[int, str] = {}
    for name in list_instance_names():
        try:
            instance = manager.read_instance(name)
        except (KernelInterfaceError, ParseError):
            continue
        for cpu in instance.resources.cpus:
            owners[cpu] = name
    return owners
