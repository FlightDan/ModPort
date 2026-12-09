"""Pin shared Git object stores at the project sandbox launch boundary."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import stat
import sys


def _open_directory(path: Path) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            child = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _alternates(descriptor: int) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        info = os.open("info", flags | os.O_DIRECTORY, dir_fd=descriptor)
    except FileNotFoundError:
        return b""
    try:
        try:
            file = os.open("alternates", flags | os.O_NONBLOCK, dir_fd=info)
        except FileNotFoundError:
            return b""
        with os.fdopen(file, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Git alternates must be a regular file")
            content = stream.read(65537)
            if len(content) > 65536:
                raise ValueError("Git alternates file exceeds sandbox bound")
            return content
    finally:
        os.close(info)


@contextmanager
def pinned_object_mounts(root: Path, workspace: Path, *, readonly: bool):
    """Keep descriptors open through exec; only Run-owned object directories are shared."""
    objects = workspace / ".git/objects"
    pending, visited, descriptors, mounts = [objects], set(), [], []
    try:
        while pending:
            original = pending.pop()
            directory = Path(os.path.normpath(original))
            if directory != objects:
                rel = directory.relative_to(root)
                owned = (
                    rel in {
                        Path("repository.git/objects"),
                        Path(".modport/sdk/.sdk/git/repo.git/objects"),
                        Path(".sdk/git/repo.git/objects"),
                    }
                    or (rel.parts[:1] == ("workspaces",) and rel.parts[-2:] == (".git", "objects"))
                )
                if not owned:
                    raise ValueError("Git alternate is not a Run-owned object directory")
            descriptor = _open_directory(original)
            if directory in visited:
                os.close(descriptor)
                continue
            descriptors.append(descriptor)
            visited.add(directory)
            if len(visited) > 64:
                raise ValueError("Git alternate graph exceeds sandbox bound")
            mode = "--bind-fd" if directory == objects and not readonly else "--ro-bind-fd"
            mounts.extend([mode, str(descriptor), str(directory)])
            for line in _alternates(descriptor).decode("utf-8").splitlines():
                if not line:
                    continue
                if len(pending) >= 64 or any(ord(ch) < 32 for ch in line):
                    raise ValueError("Git alternates exceed sandbox bound")
                alt = Path(line)
                pending.append(alt if alt.is_absolute() else directory / alt)
        if len(visited) > 1:
            file = os.memfd_create("modport-git-alternates", os.MFD_CLOEXEC)
            descriptors.append(file)
            content = "".join(f"{p}\n" for p in sorted(visited - {objects})).encode("utf-8")
            with os.fdopen(os.dup(file), "wb") as stream:
                stream.write(content)
            os.lseek(file, 0, os.SEEK_SET)
            mounts.extend(["--ro-bind-data", str(file), "/workspace/.git/objects/info/alternates"])
            for descriptor in descriptors:
                os.set_inheritable(descriptor, True)
            yield mounts
        else:
            yield []
    finally:
        for descriptor in descriptors:
            os.close(descriptor)


def shared_git_command(root: Path, workspace: Path, command: list[str], *, readonly: bool) -> list[str]:
    if not (workspace / ".git").is_dir() or not (workspace / ".git/objects").is_dir():
        return command
    code = f"import sys; sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r}); from modport.sandbox_git import main; raise SystemExit(main())"
    return [sys.executable, "-I", "-c", code, str(root), str(workspace), "readonly" if readonly else "writable", *command]


def main() -> int:
    root, workspace, command = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[4:]
    if command[:1] != ["bwrap"]:
        raise ValueError("Git sandbox launcher requires bubblewrap")
    with pinned_object_mounts(root, workspace, readonly=sys.argv[3] == "readonly") as mounts:
        idx = command.index("--chdir")
        command[idx:idx] = mounts
        os.execvp(command[0], command)
    return 1
