"""Reversible deletion, and the guard against deleting out from under a live editor.

Nothing here calls `rm -rf`. Reclaimed directories go to the Recycle Bin or
Trash so that a mistaken policy costs the user a drag-and-drop rather than a
rebuild -- or, in the worst case, their work. This tool's entire reputation
dies on one story of "it ate my project", so the default is recoverable even
though it is slower and consumes space until the bin is emptied.
"""

from __future__ import annotations

import ctypes
import errno
import os
import re
import shutil
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path, PurePath, PureWindowsPath
from urllib.parse import quote_from_bytes

from . import discovery, policy
from .sizing import EngineReport, ProjectReport, TargetSize


class DeletionRefused(OSError):
    """Raised when it is not safe to proceed."""


def _trash_name_candidates(trash_dir: Path, path: Path):
    """An unending sequence of candidate destination names for `path` in `trash_dir`.

    Unreal projects overwhelmingly reuse the same folder names --
    "DerivedDataCache", "Intermediate", "Binaries" -- so cleaning several
    projects in one run means constant collisions on the bare name. The old
    approach appended a second-resolution timestamp on the FIRST collision;
    with several items processed inside the same wall-clock second, two of
    them would compute the identical stamped name and the second `move`
    would fail outright with "already exists" (found live, 2026-08-09 --
    real cleanup run, several projects' DerivedDataCache all landed on one
    second). Preferring `<project>-<name>` fixes the common case AND makes
    the Trash readable afterward (you can tell whose DerivedDataCache it
    was); a counter is the guaranteed-unique fallback for anything that
    still collides.
    """
    yield trash_dir / path.name
    qualified = f"{path.parent.name}-{path.name}"
    yield trash_dir / qualified
    n = 2
    while True:
        yield trash_dir / f"{qualified}-{n}"
        n += 1


def _move_into_trash(path: Path, trash_dir: Path, parent_fd: int | None = None) -> Path:
    """Claim the name without ever moving into an existing directory."""
    for dest in _trash_name_candidates(trash_dir, path):
        if os.name == "nt":
            # Windows rename already refuses to replace an existing destination.
            try:
                path.rename(dest)
            except FileExistsError:
                continue
            return dest
        try:
            dest.mkdir()
        except FileExistsError:
            continue
        try:
            os.rename(path if parent_fd is None else path.name, dest, src_dir_fd=parent_fd)
        except OSError:
            dest.rmdir()
            raise
        return dest


def _trash_macos(path: Path, parent_fd: int | None = None) -> None:
    trash = Path.home() / ".Trash"
    trash.mkdir(exist_ok=True)
    try:
        _move_into_trash(path, trash, parent_fd)
    except OSError as exc:
        # Cross-volume moves into ~/.Trash fail; Finder handles those itself.
        if exc.errno != errno.EXDEV:
            raise
        script = ('on run argv\nset targetFile to POSIX file (item 1 of argv)\n'
                  'tell application "Finder" to delete targetFile\nend run')
        proc = subprocess.run(["osascript", "-", str(path.absolute())], input=script,
                              text=True, capture_output=True)
        if proc.returncode:
            raise OSError(proc.stderr.strip() or "Finder could not move the item to Trash")


def _trash_windows(path: Path) -> None:
    # SHFileOperationW with FOF_ALLOWUNDO is the documented route to the
    # Recycle Bin. The path buffer must be double-null terminated.
    FO_DELETE = 3
    FOF_SILENT = 0x0004
    FOF_NOCONFIRMATION = 0x0010
    FOF_ALLOWUNDO = 0x0040
    FOF_NOERRORUI = 0x0400

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", ctypes.c_void_p),
            ("wFunc", ctypes.c_uint),
            ("pFrom", ctypes.c_wchar_p),
            ("pTo", ctypes.c_wchar_p),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", ctypes.c_int),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", ctypes.c_wchar_p),
        ]

    op = SHFILEOPSTRUCTW(
        hwnd=None,
        wFunc=FO_DELETE,
        pFrom=str(path.absolute()) + "\0\0",
        pTo=None,
        fFlags=FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI,
        fAnyOperationsAborted=0,
        hNameMappings=None,
        lpszProgressTitle=None,
    )
    result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if op.fAnyOperationsAborted:
        raise OSError(f"Recycle Bin operation was aborted for {path}")
    if result != 0:
        raise OSError(f"SHFileOperationW failed with code {result} for {path}")


def _trash_linux(path: Path, parent_fd: int | None = None) -> None:
    trash = Path(
        os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")
    ) / "Trash"
    files, info = trash / "files", trash / "info"
    files.mkdir(parents=True, exist_ok=True)
    info.mkdir(parents=True, exist_ok=True)

    # Reserve the name by writing .trashinfo first (same "no orphaned entry"
    # guarantee as before), but pick it the same collision-proof way as macOS
    # -- see _trash_name_candidates.
    for dest in _trash_name_candidates(files, path):
        if os.path.lexists(dest):
            continue
        receipt = info / f"{dest.name}.trashinfo"
        try:
            stream = receipt.open("x", encoding="utf-8")
        except FileExistsError:
            continue
        try:
            with stream:
                stream.write(
                    "[Trash Info]\n"
                    f"Path={quote_from_bytes(os.fsencode(path.absolute()))}\n"
                    f"DeletionDate={datetime.now():%Y-%m-%dT%H:%M:%S}\n"
                )
            try:
                os.rename(path if parent_fd is None else path.name, dest, src_dir_fd=parent_fd)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                # Linux exposes the open parent even if its pathname changes.
                source = Path(f"/proc/self/fd/{parent_fd}") / path.name if parent_fd is not None else path
                shutil.move(str(source), str(dest))
        except OSError:
            if not os.path.lexists(dest):
                receipt.unlink()
            raise
        return


def send_to_trash(path: Path, parent_fd: int | None = None) -> None:
    """Move `path` to the platform's recoverable bin."""
    if sys.platform == "darwin":
        _trash_macos(path, parent_fd)
    elif os.name == "nt":
        _trash_windows(path)
    else:
        _trash_linux(path, parent_fd)


# The editor itself, not its helpers. UnrealEditorServices, UnrealTraceServer,
# zenserver and crashpad_handler all run continuously and hold no project open,
# so matching the bare substring "unreal" produces constant false positives.
_EDITOR_EXE = re.compile(
    r"^(?:UE\d*Editor|UnrealEditor|UnrealGame)"
    r"(?:-Cmd|-(?:Mac|Win64|Linux)-\w+)?(?:\.exe)?$",
    re.IGNORECASE,
)

# A windowless PyInstaller GUI still gets a visible console when it starts a
# console program unless Windows is told not to create one for the child.
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def _editor_processes() -> list[str] | None:
    """Command lines of running Unreal *editor* processes.

    Returns None when the process list could not be read at all, which the
    caller must treat as "unknown", not "none".
    """
    if os.name == "nt":
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
                "$ErrorActionPreference = 'Stop'; "
                "Get-CimInstance Win32_Process | "
                "ForEach-Object { $_.Name + '|' + $_.CommandLine }",
            ],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=_CREATE_NO_WINDOW,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        rows = []
        for line in proc.stdout.splitlines():
            name, _, cmdline = line.partition("|")
            rows.append((name.strip(), cmdline))
    else:
        # comm= is argv[0] only, so an executable path containing spaces cannot
        # be mis-split the way a whitespace-tokenized command line would be.
        names = subprocess.run(
            ["ps", "-Ao", "pid=,comm="], capture_output=True, text=True, errors="replace"
        )
        args = subprocess.run(
            ["ps", "-Ao", "pid=,command="], capture_output=True, text=True, errors="replace"
        )
        if names.returncode != 0 or args.returncode != 0:
            return None

        by_pid: dict[str, str] = {}
        for line in args.stdout.splitlines():
            pid, _, cmdline = line.strip().partition(" ")
            by_pid[pid] = cmdline
        rows = []
        for line in names.stdout.splitlines():
            pid, _, comm = line.strip().partition(" ")
            rows.append((comm, by_pid.get(pid, "")))

    return [
        cmdline
        for comm, cmdline in rows
        if _EDITOR_EXE.match(os.path.basename(comm.strip()))
    ]


# Distinct from None, which means "the process list could not be read".
_QUERY_SYSTEM = object()


def editor_is_running(project_root: Path, processes=_QUERY_SYSTEM, *,
                      project_file: Path | None = None) -> bool:
    """True if an Unreal editor appears to have this project open.

    Deliberately conservative: when the process list cannot be read, this
    reports True so the caller declines to delete.
    """
    # Some project workflows leave an explicit editor lock in Saved. A stale
    # lock is safer to surface as a skip than to remove automatically.
    try:
        (project_root / "Saved" / "Editor.lock").lstat()
    except FileNotFoundError:
        pass
    except OSError:
        return True
    else:
        return True

    if processes is _QUERY_SYSTEM:
        try:
            processes = _editor_processes()
        except (OSError, subprocess.SubprocessError):
            return True
    if processes is None:
        return True

    try:
        root = project_root.resolve()
    except (OSError, RuntimeError):
        return True
    descriptors = [project_file]
    if processes and project_file is not None:
        # Multiple descriptors can share the same caches. An editor opened
        # with just a sibling filename must block cleanup for all of them.
        try:
            descriptors.extend(p for p in root.iterdir()
                               if p != project_file and p.suffix.casefold() == ".uproject")
        except OSError:
            return True
    return any(_editor_matches(cmdline, root, descriptor)
               for cmdline in processes for descriptor in descriptors)


def _editor_matches(cmdline: str, root: PurePath, project_file: PurePath | None) -> bool:
    if not cmdline.strip():
        return True  # known editor with unreadable arguments
    root_text = root.as_posix().rstrip("/")
    name = project_file.name if project_file else root.name + ".uproject"
    if isinstance(root, PureWindowsPath):
        cmdline = cmdline.replace("\\", "/")
    if isinstance(root, PureWindowsPath) or sys.platform == "darwin":
        cmdline, root_text, name = cmdline.casefold(), root_text.casefold(), name.casefold()
    if project_file is not None and ".uproject" not in cmdline.casefold():
        return True  # project chosen after launch, or opened by a short name
    return root_text + "/" in cmdline or bool(re.search(
        r"(?:^|[/\s\"'=])" + re.escape(name) + r"(?:$|[\s\"'])", cmdline
    ))


def delete_permanently(path: Path, parent_fd: int | None = None) -> None:
    """Remove `path` outright, with no way back.

    Trashing and permanent deletion are not interchangeable: on the same
    volume, moving a directory to the Trash frees no disk space at all until
    the bin is emptied. A user cleaning up because they are out of space needs
    this one -- but it is never the default.
    """
    if parent_fd is not None and sys.version_info >= (3, 11):
        shutil.rmtree(path.name, dir_fd=parent_fd)
    else:
        shutil.rmtree(path)


@contextmanager
def _target_parent(root: Path, path: Path):
    """Anchor POSIX operations to the validated parent across directory renames."""
    if os.name == "nt":
        yield None
        return
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    with ExitStack() as stack:
        fd = os.open(root, flags)
        stack.callback(os.close, fd)
        for part in path.parent.relative_to(root).parts:
            fd = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd


def reclaim(path: Path, dry_run: bool = True, permanent: bool = False, *,
            root: Path | None = None, identity: tuple[int, int] | None = None) -> None:
    """Delete one resolved target. Callers must have passed it through policy first."""
    if dry_run:
        return
    root = root if root is not None else path.parent
    try:
        policy._assert_deletable(root, path)
    except ValueError as exc:
        raise DeletionRefused(str(exc)) from exc
    with _target_parent(root, path) as parent_fd:
        current = (path.lstat() if parent_fd is None else
                   os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False))
        if policy.is_link_like(current) or (
            identity is not None and (current.st_dev, current.st_ino) != identity
        ):
            raise DeletionRefused(f"target changed since scan: {path}")
        if permanent:
            delete_permanently(path, parent_fd)
        else:
            send_to_trash(path, parent_fd)


def reclaim_target(report: ProjectReport | EngineReport, size: TargetSize,
                   *, dry_run: bool, permanent: bool) -> None:
    """Honor policy changes made between the scan and an actual cleanup."""
    if dry_run:
        return
    if isinstance(report, ProjectReport):
        root = report.project.root
        try:
            current = policy.load_policy(root, report.base_policy)
        except ValueError as exc:
            raise DeletionRefused(str(exc)) from exc
        if (size.target.key in ("binaries", "plugin_binaries")
                and current.keep_binaries_for_cpp and report.project.is_cpp):
            raise DeletionRefused(f"keeping C++ binaries: {root}")
        if not current.enabled or current != report.policy:
            raise DeletionRefused(f"project policy changed; rescan {root}")
    else:
        root = report.engine.root
        if size.target.source_builds_only and discovery._is_installed_build(root):
            raise DeletionRefused(f"source build no longer confirmed: {root}")
    reclaim(size.path, False, permanent, root=root, identity=size.identity)
