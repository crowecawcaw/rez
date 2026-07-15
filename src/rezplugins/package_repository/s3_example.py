# SPDX-License-Identifier: Apache-2.0
# Copyright Contributors to the Rez Project


"""
EXAMPLE: S3-backed package repository (publish + localize round-trip).

This module is an *illustrative example* showing how a package repository
plugin can back a variant's payload with an object store (Amazon S3) and
support a coherent round-trip:

  * WRITE / publish  -- ``install_variant`` uploads the built payload to S3.
  * READ  / localize -- ``cache_variant`` downloads that same payload onto a
                        worker's local disk (into the package cache).

The key insight
---------------
There is **no separate "create_artifact" core hook**, and none is needed.
"Getting a payload into S3" is not a distinct concept -- it is simply what
*this repository's own* ``install_variant`` does. Installing a variant into
an S3-backed repository *is* the act of uploading it to S3. The write side is
therefore just the plugin overriding ``install_variant``; it requires no new
machinery in rez core.

The genuinely new capability is on the *read* side: getting a payload from the
object store onto an individual render worker's local disk without requiring a
shared NFS mount. That gap is filled by the ``cache_variant`` read-side hook
defined on the ``PackageRepository`` base class (see
``rez.package_repository.PackageRepository.cache_variant``). When rez
materializes a variant into the local package cache (see
``rez.package_cache.PackageCache.add_variant``) it no longer hardcodes a
``shutil.copytree`` of the variant's on-disk root; instead it calls::

    variant.repository.cache_variant(variant, rootpath)

which this plugin overrides to pull the payload straight from S3.

Because ``install_variant`` (upload) and ``cache_variant`` (download) both
derive their S3 object key from the *same* private helper
(``_s3_key_for_variant``), the round-trip is internally consistent: whatever
publish wrote, localize can find.

The mental model
----------------
Workers do not need an NFS mount of the package repository. Package
*definitions* (metadata) are still resolved as normal, but the heavy payloads
are pulled from S3 on demand, per variant, only onto the workers that actually
need them.

How a package gets from author to render worker
------------------------------------------------
  1. An author builds a package variant locally (``rez-build``).
  2. ``rez-release`` installs the variant into this S3-backed repository.
     ``install_variant`` writes the package *definition* (via the inherited
     filesystem behavior) **and uploads the payload tarball to S3**. This is
     the publish step -- no separate hook involved.
  3. On a render worker, ``rez-env`` resolves the environment. Resolution only
     needs the definition/metadata, not the payload.
  4. When the worker's package cache materializes the variant, it calls
     ``cache_variant``, which downloads the payload tarball from S3 (the same
     key that step 2 uploaded) and extracts it onto the worker's local disk.

This file subclasses the ``filesystem`` repository so that metadata resolution
(finding packages/variants, resolving versions, writing package definitions,
etc.) continues to work exactly as it does on disk -- only the payload
*upload* and *caching* steps are customized. In a real deployment you would
likely resolve metadata from S3 too, but that is out of scope for this focused
example.

How you would configure it
---------------------------
A user would reference this repository via a package path using the plugin's
registered name, e.g.::

    export REZ_PACKAGES_PATH="s3_example@/path/to/local/metadata:$REZ_PACKAGES_PATH"

and would provide the S3 bucket / key derivation details however their site
prefers (config, environment variables, or a package attribute). The bits a
real implementation must flesh out are called out inline below with EXAMPLE /
TODO comments:

  * key derivation   -- how a variant maps to a stable, unique S3 object key
  * credential/config handling -- bucket name, region, auth
  * artifact format  -- what exactly goes in the tarball, compression, etc.
  * tar safety       -- validate member paths before extracting (path
                        traversal), verify integrity
  * error handling   -- retries, integrity checks, partial-download cleanup
  * atomicity        -- upload/download should be all-or-nothing

NOTE: ``boto3`` is imported lazily inside the methods so that this example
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
    """EXAMPLE repository that publishes and caches variant payloads via S3.

    Inherits all metadata/resolution behavior from the filesystem repository.
    It overrides two methods to demonstrate the payload round-trip:

      * ``install_variant`` -- WRITE side: install the definition (via the
        base class) and upload the payload tarball to S3.
      * ``cache_variant``   -- READ side: download that same payload tarball
        from S3 into the local package cache.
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
    # If ``_S3_BUCKET`` is empty/None, both ``install_variant`` and
    # ``cache_variant`` fall back to the base-class filesystem behavior, so
    # this example is safe to load without any S3 setup.
    _S3_BUCKET: str | None = os.environ.get("REZ_S3_EXAMPLE_BUCKET") or None
    _S3_PREFIX: str = os.environ.get("REZ_S3_EXAMPLE_PREFIX", "rez-payloads")

    # -- shared key derivation ------------------------------------------------

    def _s3_key_for_variant(self, variant) -> str:
        """EXAMPLE: derive the S3 object key for a variant's payload tarball.

        This is the single source of truth for the object key, used by BOTH
        ``install_variant`` (upload) and ``cache_variant`` (download). Keeping
        one helper is what makes the publish -> localize round-trip
        internally consistent: whatever key we upload to is exactly the key we
        later download from.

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

    def _s3_client(self):
        """EXAMPLE: lazily construct a boto3 S3 client.

        boto3 is imported lazily so it never becomes a hard rez dependency.
        The import is guarded so a missing dependency yields a clear,
        actionable error rather than an opaque ImportError deep in the stack.

        TODO(real implementation): configure region, credentials, retries and
        timeouts here (or accept a pre-built client) rather than relying on
        ambient credential discovery.
        """
        try:
            import boto3
        except ImportError as e:
            raise ImportError(
                "The s3_example package repository requires the 'boto3' "
                "package. Install it with 'pip install boto3' to use this "
                "plugin. (original error: %s)" % e
            )
        return boto3.client("s3")

    # -- WRITE side: publish --------------------------------------------------

    def install_variant(self, variant_resource, dry_run=False, overrides=None):
        """Install a variant AND upload its payload to S3 (the publish step).

        Installing a variant into an S3-backed repository *is* the act of
        publishing it to S3 -- there is no separate "create_artifact" hook and
        none is required. This override does two things:

          1. Delegates to ``super().install_variant(...)`` so the package
             *definition* and metadata are written using the normal filesystem
             behavior. This returns the installed ``VariantResource``.
          2. Tars + gzips the installed payload root and uploads it to S3 at
             the key derived by ``_s3_key_for_variant`` -- the same key
             ``cache_variant`` will later download from.

        Matches the base ``FileSystemPackageRepository.install_variant``
        signature: ``(variant_resource, dry_run=False, overrides=None)``.
        """
        # Step 1: let the filesystem repo write the definition/metadata and
        # give us back the installed variant. We always do this, S3 or not.
        variant = super().install_variant(
            variant_resource, dry_run=dry_run, overrides=overrides)

        # Nothing is actually written on a dry run, so there is no payload to
        # upload. Return the (simulated) variant unchanged.
        if dry_run:
            return variant

        # If S3 isn't configured, behave exactly like a filesystem repo: the
        # definition has been installed and there is nothing to upload.
        if not self._S3_BUCKET:
            return variant

        # Step 2: upload the payload. The installed variant's ``root`` is the
        # on-disk directory holding the built payload for this variant.
        payload_root = variant.root
        if not payload_root or not os.path.isdir(payload_root):
            # No payload directory to publish (e.g. a variant with no root).
            # A real implementation may want to warn here.
            return variant

        key = self._s3_key_for_variant(variant)
        client = self._s3_client()

        # Tar+gzip the payload to a temp file, then upload it. Using a temp
        # file (rather than streaming) keeps the example simple and readable.
        tmp_fd, tmp_path = tempfile.mkstemp(suffix=".tar.gz")
        os.close(tmp_fd)
        try:
            # TODO(real implementation): decide exactly what belongs in the
            # artifact, add integrity metadata (checksums), and consider
            # streaming for very large payloads.
            with tarfile.open(tmp_path, "w:gz") as tar:
                # ``arcname="."`` stores payload contents at the tar root so
                # that extraction into a fresh ``location`` reproduces the
                # payload directory layout (mirrors the read side below).
                tar.add(payload_root, arcname=".")

            # TODO(real implementation): make this atomic/idempotent (e.g.
            # upload to a temp key then copy, verify checksums, add retries).
            client.upload_file(tmp_path, self._S3_BUCKET, key)
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass

        return variant

    # -- READ side: localize --------------------------------------------------

    def cache_variant(self, variant, location):
        """Pull a variant's payload from S3 into the local cache ``location``.

        This is the read-side counterpart to ``install_variant``: it downloads
        the tarball that publish uploaded (same key, via
        ``_s3_key_for_variant``) and extracts it onto the worker's local disk.

        Falls back to the base-class filesystem behavior when no S3 bucket is
        configured, or when the expected artifact does not exist in S3.
        """
        # If S3 isn't configured, behave exactly like a filesystem repo.
        if not self._S3_BUCKET:
            return super().cache_variant(variant, location)

        # Reuse the SAME key-derivation helper as install_variant so the
        # round-trip is consistent.
        key = self._s3_key_for_variant(variant)
        client = self._s3_client()

        from botocore.exceptions import BotoCoreError, ClientError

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
