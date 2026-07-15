# SPDX-License-Identifier: Apache-2.0
# Copyright Contributors to the Rez Project


"""
Example S3-backed package repository (write-side hook demonstration).

This module is an ILLUSTRATIVE EXAMPLE. It shows how a remote/object-store
package repository can publish variant payloads to Amazon S3 by overriding the
``create_artifact`` write-side hook that was added to
``rez.package_repository.PackageRepository``.

How it works
------------
This repository subclasses the standard filesystem repository, so packages are
still installed to a local ``LOCATION`` on disk exactly as usual. Once a variant
has been installed, ``install_variant`` calls ``create_artifact(variant)``. The
override below packages the installed variant's payload root as a ``.tar.gz``
and uploads it to an S3 bucket under a key derived from the variant.

This is the symmetric partner to the read-side ``cache_variant`` hook: a real
implementation would provide a corresponding read hook that, on cache miss,
pulls the artifact back down from S3 and unpacks it locally.

Dependencies
------------
This example depends on ``boto3``. It is imported LAZILY inside the method that
needs it (never at import time), so that:

  * ``boto3`` is NOT a hard dependency of rez, and
  * the plugin module can always be imported/registered even when boto3 is
    absent (you only pay the cost if you actually publish an artifact).

Configuration (example)
-----------------------
A user would enable this plugin like any other package repository plugin and
point a repository path at it, e.g. in ``rezconfig``::

    plugin_path = ["/path/to/dir/containing/this/module"]

    packages_path = [
        "s3_example@/local/install/path",
    ]

...and configure the target bucket/prefix via this plugin's settings, e.g.::

    plugins:
        package_repository:
            s3_example:
                bucket: "my-rez-packages"
                prefix: "artifacts"

(The settings wiring is left as an exercise for a real implementation; this
example reads the bucket/prefix from attributes with sensible fallbacks so the
demonstration stays self-contained.)
"""
from __future__ import annotations

import os
import io
import tarfile

from rez.utils.logging_ import print_info, print_warning

# NOTE: We import the filesystem repository plugin class and reuse *all* of its
# install/resolve behavior. Only the write-side publishing hook is overridden.
from rezplugins.package_repository.filesystem import FileSystemPackageRepository


class S3ExamplePackageRepository(FileSystemPackageRepository):
    """Example filesystem repository that also publishes payloads to S3.

    Everything about resolving and installing packages is inherited unchanged
    from `FileSystemPackageRepository`. The only addition is `create_artifact`,
    which runs after each successful (non-dry-run) install.
    """

    # ---- EXAMPLE knobs -------------------------------------------------------
    # A real implementation would source these from the plugin's config section
    # (see the module docstring) and/or environment. They are attributes here so
    # the example is easy to read and override in a subclass/test.
    bucket = os.environ.get("REZ_S3_EXAMPLE_BUCKET", "my-rez-packages")
    prefix = os.environ.get("REZ_S3_EXAMPLE_PREFIX", "artifacts")

    @classmethod
    def name(cls) -> str:
        # The repository "type" string used in packages_path entries, e.g.
        # "s3_example@/install/path".
        return "s3_example"

    def _artifact_key(self, variant_resource) -> str:
        """Derive the S3 object key for a variant.

        EXAMPLE key derivation. A real implementation should choose a stable,
        collision-free scheme. Variant handles include the family name, version
        and the variant index, which together uniquely identify the payload.
        """
        handle = variant_resource.handle.to_dict()
        name = handle.get("variables", {}).get("name", variant_resource.name)
        version = handle.get("variables", {}).get("version", "") or "_no_version"
        index = handle.get("variables", {}).get("index")
        index_part = "all" if index is None else str(index)

        # e.g. artifacts/maya/2024.1/0.tar.gz
        return "/".join(
            part for part in (self.prefix, name, version, f"{index_part}.tar.gz")
            if part
        )

    def create_artifact(self, variant_resource) -> None:
        """Publish the installed variant's payload to S3.

        Called by ``install_variant`` after a successful (non-dry-run) install.

        This EXAMPLE:
          1. resolves the variant's on-disk payload root,
          2. tar+gzips it in memory, and
          3. uploads the tarball to S3 under a derived key.

        A production implementation would flesh out: robust key derivation,
        the artifact format/compression, streaming for large payloads,
        credential/region handling, retries, and error handling.
        """
        # Resolve the payload root that was just written to local disk. Combined
        # package resources and some resource types have no root; skip those.
        root = variant_resource.root
        if not root or not os.path.isdir(root):
            print_warning(
                "s3_example: variant %r has no payload root to publish; skipping",
                variant_resource
            )
            return

        # --- Lazy boto3 import ------------------------------------------------
        # Imported here (not at module scope) so boto3 stays an OPTIONAL, soft
        # dependency. If it's missing we emit a helpful message rather than
        # breaking the (behavior-preserving) install.
        try:
            import boto3
        except ImportError:
            print_warning(
                "s3_example: boto3 is required to publish artifacts to S3 "
                "(`pip install boto3`); skipping publish of %r",
                variant_resource
            )
            return

        key = self._artifact_key(variant_resource)

        # --- Package the payload ---------------------------------------------
        # EXAMPLE: tar+gzip the payload root into an in-memory buffer. For large
        # payloads a real implementation would stream to a temp file / multipart
        # upload instead of buffering everything in memory.
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            # arcname="" keeps paths relative to the payload root.
            tar.add(root, arcname="")
        buf.seek(0)

        # --- Upload to S3 -----------------------------------------------------
        # EXAMPLE: relies on the ambient AWS credential chain (env vars, shared
        # config, instance profile, etc). A real implementation might accept an
        # explicit session/region/endpoint and handle upload errors/retries.
        try:
            s3 = boto3.client("s3")
            s3.upload_fileobj(buf, self.bucket, key)
        except Exception as e:  # noqa: BLE001 (example: broad catch on purpose)
            print_warning(
                "s3_example: failed to publish %r to s3://%s/%s: %s",
                variant_resource, self.bucket, key, e
            )
            return

        print_info(
            "s3_example: published variant payload to s3://%s/%s",
            self.bucket, key
        )

        # The symmetric read hook (cache_variant) would, on a local cache miss,
        # download s3://{bucket}/{key} and unpack it back to the payload root so
        # a remote client can consume the variant without a shared filesystem.


def register_plugin() -> type[S3ExamplePackageRepository]:
    return S3ExamplePackageRepository
