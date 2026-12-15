# Copyright 2026 Multikernel Technologies, Inc.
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
The root filesystem kerf load builds for an instance, and its release.
"""

import shutil
from pathlib import Path

import click

from .daxfs import DaxfsError, unmount_daxfs
from .docker.image import KERF_ROOTFS_DIR


def release_rootfs(instance_name: str, verbose: bool = False) -> None:
    """
    Unmount an instance's daxfs image, giving its memory back to the pool,
    and remove the rootfs extracted for it. Either may be absent.
    """
    try:
        unmount_daxfs(instance_name)
        if verbose:
            click.echo(f"✓ Unmounted daxfs image for '{instance_name}'")
    except DaxfsError as e:
        click.echo(f"Warning: {e}", err=True)

    rootfs_path = Path(KERF_ROOTFS_DIR) / instance_name
    if rootfs_path.exists():
        try:
            shutil.rmtree(rootfs_path)
            if verbose:
                click.echo(f"✓ Cleaned up rootfs: {rootfs_path}")
        except OSError as e:
            click.echo(f"Warning: Failed to clean up rootfs: {e}", err=True)
