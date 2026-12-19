"""Directory lookups for a kvgit worktree or snapshot."""

from monkeyfs import VirtualFS


class KvgitFS(VirtualFS):
    """Keep opening a workspace proportional to the paths it actually uses.

    VirtualFS normally collects every metadata row on the first isdir or
    exists probe. On a kvgit branch even chdir to the workspace root would
    then read the entire tree. Use MonkeyFS's own single-row lookup and
    implicit directory cache so writes and invalidate() still govern both.
    """

    def isdir(self, path: str) -> bool:
        canonical = self._canonical_path(path)
        if canonical == "/":
            return True
        meta = self._meta_at(canonical)
        if meta is None:
            # Arbitrary existence probes must not grow the cache indefinitely.
            self._meta_cache.pop(canonical, None)
        elif meta.is_dir:
            return True

        # A directory can exist just because a file lives beneath it.
        return canonical in self._ensure_dir_cache()

    def exists(self, path: str) -> bool:
        return self.isfile(path) or self.isdir(path)

    def write_many(self, files: dict[str, bytes]) -> None:
        # Preserve VirtualFS's batched metadata read for bulk validation.
        if len(files) > 1:
            self._meta_all()
        super().write_many(files)
