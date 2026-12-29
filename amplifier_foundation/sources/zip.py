"""Zip source handler for zip+https:// and zip+file:// URIs."""

from __future__ import annotations

import hashlib
import shutil
import tempfile
import zipfile
from pathlib import Path
from urllib.request import urlopen

from amplifier_foundation.exceptions import BundleNotFoundError
from amplifier_foundation.paths.resolution import ParsedURI
from amplifier_foundation.paths.resolution import ResolvedSource
from amplifier_foundation.paths.resolution import describe_cross_platform_path_mismatch
from amplifier_foundation.paths.resolution import file_uri_to_local_path
from amplifier_foundation.paths.resolution import resolve_contained_subpath
from amplifier_foundation.paths.resolution import strip_uri_drive_prefix


class ZipSourceHandler:
    """Handler for zip+https:// and zip+file:// URIs.

    Downloads/copies zip archives, extracts to cache, returns local path.
    Uses content-addressable storage (hash of URI).
    """

    def can_handle(self, parsed: ParsedURI) -> bool:
        """Check if this handler can handle the given URI."""
        return parsed.is_zip

    async def resolve(self, parsed: ParsedURI, cache_dir: Path) -> ResolvedSource:
        """Resolve zip URI to local extracted path.

        Args:
            parsed: Parsed URI components.
            cache_dir: Directory for caching extracted content.

        Returns:
            ResolvedSource with active_path and source_root.

        Raises:
            BundleNotFoundError: If download/extraction fails.
        """
        # Build the source URL (without zip+ prefix)
        inner_scheme = parsed.scheme.replace("zip+", "")

        if inner_scheme == "file":
            raw_zip_path = file_uri_to_local_path(parsed)

            # Same cross-OS hazard FileSourceHandler.resolve() guards against
            # (GAP-007): Path() silently accepts a foreign-OS absolute path and
            # coerces it into a nonsense local one, so a POSIX-authored
            # `zip+file:///home/x/a.zip` resolved on Windows becomes
            # `C:\home\x\a.zip` and fails below with a bare "Zip file not
            # found" -- sending the user hunting for a file that was never
            # expected to exist on this machine. Fail loud with the real reason
            # instead. Checked before Path() so the message names the path the
            # user actually wrote.
            mismatch = describe_cross_platform_path_mismatch(raw_zip_path)
            if mismatch:
                raise BundleNotFoundError(mismatch)

            # A `zip+file:///C:/a.zip` URI parses to the path "/C:/a.zip":
            # the leading slash is the URI's authority separator, not a
            # filesystem root. Left in place, Path() reads it as rooted-but-
            # driveless and resolves it against whatever the *current* drive
            # happens to be rather than the drive the user named.
            local_zip_path = strip_uri_drive_prefix(raw_zip_path)
            if "\x00" in local_zip_path:
                raise BundleNotFoundError(
                    f"Invalid zip file path (contains NUL byte): {local_zip_path!r}"
                )

            # Local zip file
            zip_path = Path(local_zip_path)
            source_uri = str(zip_path)
        else:
            # Remote zip (https, http)
            zip_path = None
            source_uri = f"{inner_scheme}://{parsed.host}{parsed.path}"

        # Create cache key from URI
        cache_key = hashlib.sha256(source_uri.encode()).hexdigest()[:16]
        zip_name = Path(parsed.path).stem or "archive"
        if "\x00" in zip_name:
            raise BundleNotFoundError(
                f"Invalid zip archive path (contains NUL byte): {parsed.path!r}"
            )
        extract_path = cache_dir / f"{zip_name}-{cache_key}"

        # Check if already cached (before checking if source exists)
        if extract_path.exists():
            resolved_extract = extract_path.resolve()
            result_path = resolved_extract
            if parsed.subpath:
                try:
                    result_path = resolve_contained_subpath(
                        resolved_extract, parsed.subpath
                    )
                except ValueError as exc:
                    raise BundleNotFoundError(str(exc)) from exc
            if result_path.exists():
                return ResolvedSource(
                    active_path=result_path, source_root=resolved_extract
                )

        # Now check if source exists (for local files)
        if inner_scheme == "file" and zip_path:
            try:
                zip_exists = zip_path.exists()
            except (OSError, ValueError) as exc:
                raise BundleNotFoundError(
                    f"Invalid zip file path {zip_path}: {exc}"
                ) from exc
            if not zip_exists:
                raise BundleNotFoundError(f"Zip file not found: {zip_path}")

        # Ensure cache directory exists
        cache_dir.mkdir(parents=True, exist_ok=True)

        # Remove partial extraction if exists
        if extract_path.exists():
            shutil.rmtree(extract_path)

        try:
            if inner_scheme == "file" and zip_path:
                # Extract directly from local zip
                self._extract_zip(zip_path, extract_path)
            else:
                # Download then extract
                self._download_and_extract(source_uri, extract_path)
        except Exception as e:
            # Clean up on failure
            if extract_path.exists():
                shutil.rmtree(extract_path)
            raise BundleNotFoundError(f"Failed to extract {source_uri}: {e}") from e

        # Return path with subpath if specified (strictly contained in extract_path)
        resolved_extract = extract_path.resolve()
        result_path = resolved_extract
        if parsed.subpath:
            try:
                result_path = resolve_contained_subpath(
                    resolved_extract, parsed.subpath
                )
            except ValueError as exc:
                raise BundleNotFoundError(str(exc)) from exc

        if not result_path.exists():
            raise BundleNotFoundError(
                f"Subpath not found after extraction: {parsed.subpath}"
            )

        return ResolvedSource(active_path=result_path, source_root=resolved_extract)

    def _extract_zip(self, zip_path: Path, extract_path: Path) -> None:
        """Extract a zip file to the target path.

        Args:
            zip_path: Path to zip file.
            extract_path: Directory to extract to.
        """
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(extract_path)

    def _download_and_extract(self, url: str, extract_path: Path) -> None:
        """Download a zip from URL and extract it.

        Args:
            url: URL to download from.
            extract_path: Directory to extract to.
        """
        # Download to temp file
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
            tmp_path = Path(tmp.name)
            try:
                with urlopen(url, timeout=60) as response:  # noqa: S310
                    tmp.write(response.read())

                # Extract
                self._extract_zip(tmp_path, extract_path)
            finally:
                # Clean up temp file
                tmp_path.unlink(missing_ok=True)
