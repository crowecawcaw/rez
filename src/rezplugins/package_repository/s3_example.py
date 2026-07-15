# SPDX-License-Identifier: Apache-2.0
# Copyright Contributors to the Rez Project


"""
EXAMPLE: S3-backed package repository.

This module is an *illustrative example* showing how a package repository
plugin can customize the way a variant's payload is pulled into the local
package cache, by overriding the ``cache_variant`` read-side hook that is
defined on the ``PackageRepository`` base class.

What this demonstrates
-----------------------
When rez materializes a variant into the local package cache (see
``rez.package_cache.PackageCache.add_variant``), it no longer hardcodes a
``shutil.copytree`` of the variant's on-disk root. Instead, it calls::

    variant.repository.cache_variant(variant, rootpath)

The default implementation on ``PackageRepository`` preserves the historical
behavior (a plain filesystem copy). A repository whose payloads live in a
remote object store can override ``cache_variant`` to fetch the payload
directly from that store into the cache. This example pulls a per-variant
tarball from Amazon S3 and extracts it into the cache location, falling back
to the base-class filesystem copy when no S3 artifact is configured.

This file subclasses the ``filesystem`` repository so that metadata resolution
(finding packages/variants, resolving versions, etc.) continues to work
exactly as it does on disk -- only the payload *caching* step is customized.
In a real deployment you would likely resolve metadata from S3 too, but that
is out of scope for this focused example.

How you would configure it
---------------------------
A user would reference this repository via a package path using the plugin's
registered name, e.g.::

    export REZ_PACKAGES_PATH="s3_example@/path/to/local/metadata:$REZ_PACKAGES_PATH"

and would provide the S3 bucket / key derivation details however their site
prefers (config, environment variables, or a package attribute). The bits a
real implementation must flesh out are called out inline below with EXAMPLE /
TODO comments:

  * key derivation   -- how a variant maps to an S3 object key
  * credential/config handling -- bucket name, region, auth
  * error handling   -- retries, integrity checks, partial-download cleanup

NOTE: ``boto3`` is imported lazily inside the method so that this example
never becomes a hard dependency of rez. Installing boto3 is only required if
you actually use this plugin.
"""
from __future__ import annotations

import os
import os.path
import tarfile
import tempfile

from rezplugins.package_repository.filesystem import FileSystemPackageRepository


class S3ExamplePackageRepository(FileSystemPackageRepository):
    """EXAMPLE repository that caches variant payloads from S3.

    Inherits all metadata/resolution behavior from the filesystem repository
    and only overrides ``cache_variant`` to demonstrate the remote-payload
    read-side hook.
    """

    @classmethod
    def name(cls) -> str:
        # The name used in package paths, e.g. "s3_example@/some/location".
        return "s3_example"

    # -- EXAMPLE configuration ------------------------------------------------
    #
    # A real plugin would source these from rez config, environment variables,
    # or a site-specific mechanism. They are hardcoded here purely to keep the
    # example self-contained and readable.
    #
    # If ``_S3_BUCKET`` is empty/None, ``cache_variant`` falls back to the
    # base-class filesystem copy, so this example is safe to load without any
    # S3 setup.
    _S3_BUCKET: str | None = os.environ.get("REZ_S3_EXAMPLE_BUCKET") or None
    _S3_PREFIX: str = os.environ.get("REZ_S3_EXAMPLE_PREFIX", "rez-payloads")

    def _s3_key_for_variant(self, variant) -> str:
        """EXAMPLE: derive the S3 object key for a variant's payload tarball.

        TODO(real implementation): the mapping from a variant to a stable,
        unique object key is the crux of a real plugin. A robust scheme would
        incorporate the package name, version, and a variant hash so that
        different variants of the same package don't collide. Here we use a
        simple, readable layout for illustration only.
        """
        package = variant.parent
        # ``variant.index`` disambiguates variants within a single package.
        variant_index = "all" if variant.index is None else str(variant.index)
        return "{prefix}/{name}/{version}/{index}.tar.gz".format(
            prefix=self._S3_PREFIX.rstrip("/"),
            name=package.name,
            version=str(package.version),
            index=variant_index,
        )

    def cache_variant(self, variant, location):
        """Pull a variant's payload from S3 into the local cache ``location``.

        Falls back to the base-class filesystem behavior when no S3 bucket is
        configured, or when the expected artifact does not exist in S3.
        """
        # If S3 isn't configured, behave exactly like a filesystem repo.
        if not self._S3_BUCKET:
            return super().cache_variant(variant, location)

        # EXAMPLE: lazily import boto3 so it is never a hard rez dependency.
        # Guard the import so a missing dependency yields a clear, actionable
        # error rather than an opaque ImportError deep in the call stack.
        try:
            import boto3
            from botocore.exceptions import BotoCoreError, ClientError
        except ImportError as e:
            raise ImportError(
                "The s3_example package repository requires the 'boto3' "
                "package. Install it with 'pip install boto3' to use this "
                "plugin. (original error: %s)" % e
            )

        key = self._s3_key_for_variant(variant)
        client = boto3.client("s3")

        # EXAMPLE: check that the artifact actually exists in S3. If it does
        # not, fall back to the filesystem copy so that packages which have
        # not (yet) been uploaded to S3 still cache correctly.
        try:
            client.head_object(Bucket=self._S3_BUCKET, Key=key)
        except (BotoCoreError, ClientError):
            # TODO(real implementation): distinguish "not found" (fall back)
            # from transient/auth errors (which should probably be raised or
            # retried rather than silently masked).
            return super().cache_variant(variant, location)

        # Download the payload tarball to a temp file, then extract it into the
        # cache location. ``location`` must not already exist (the package
        # cache creates a fresh increment directory for each copy), so we
        # create it here to mirror ``shutil.copytree``'s semantics.
        os.makedirs(location)

        tmp_fd, tmp_path = tempfile.mkstemp(suffix=".tar.gz")
        os.close(tmp_fd)
        try:
            # TODO(real implementation): add retries, checksum verification,
            # and progress reporting for large payloads.
            client.download_file(self._S3_BUCKET, key, tmp_path)

            with tarfile.open(tmp_path, "r:gz") as tar:
                # NOTE: extraction of untrusted tarballs can be a security risk
                # (path traversal). A real implementation should validate
                # member paths before extracting. Kept simple here for clarity.
                tar.extractall(path=location)
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def register_plugin() -> type[S3ExamplePackageRepository]:
    return S3ExamplePackageRepository
