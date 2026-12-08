"""Hand an FCPXML timeline to the open DaVinci Resolve Studio project.

Resolve's scripting module connects to a running Resolve over a socket, and that
call can sit there if Resolve is not running. Nothing in this module imports
DaVinciResolveScript at import time, and import_timeline() runs it in a child
process with a timeout so the GUI cannot block on it.

The button stays available when the module file is on disk (a fast stat).
Actually importing is only attempted when the user clicks Send.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Optional


def _candidate_module_dirs() -> list:
    dirs = []
    env = os.environ.get("RESOLVE_SCRIPT_API")
    if env:
        root = Path(env)
        dirs.append(root / "Modules")
        dirs.append(root)
    if sys.platform == "darwin":
        dirs.append(Path("/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules"))
    elif sys.platform.startswith("win"):
        programdata = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
        dirs.append(programdata / "Blackmagic Design" / "DaVinci Resolve" / "Support" / "Developer" / "Scripting" / "Modules")
    else:
        dirs.append(Path("/opt/resolve/Developer/Scripting/Modules"))
        dirs.append(Path.home() / "resolve" / "Developer" / "Scripting" / "Modules")
    return dirs


def resolve_module_dir() -> Optional[Path]:
    """Directory that contains DaVinciResolveScript.py, or None. Does not import it."""
    for d in _candidate_module_dirs():
        if (d / "DaVinciResolveScript.py").is_file():
            return d
    return None


_IMPORTER = r"""
import os, sys
sys.path.insert(0, os.environ["RESOLVE_MODULES"])
try:
    import DaVinciResolveScript as dvr
except Exception as exc:
    sys.exit("Could not import DaVinciResolveScript: %s" % exc)
resolve = dvr.scriptapp("Resolve")
if resolve is None:
    sys.exit("Resolve is not running, or this is not Resolve Studio (scripting did not connect).")
pm = resolve.GetProjectManager()
project = pm.GetCurrentProject() if pm else None
if project is None:
    sys.exit("No Resolve project is open.")
pool = project.GetMediaPool()
if pool is None:
    sys.exit("The current project has no media pool.")
timeline = pool.ImportTimelineFromFile(os.environ["RESOLVE_FCPXML"])
if not timeline:
    sys.exit("ImportTimelineFromFile did not return a timeline. The FCPXML may have been rejected.")
name = ""
try:
    name = timeline.GetName() or ""
except Exception:
    name = ""
print(name or "Imported.")
"""


def import_timeline(fcpxml: Path, timeout: float = 20.0) -> tuple:
    """Import `fcpxml` into the current Studio project.

    Returns (ok, message). On timeout the child is killed and ok is False.
    This never imports the Resolve module in the caller's process.
    """
    fcpxml = Path(fcpxml)
    if not fcpxml.is_file():
        return False, f"FCPXML not found: {fcpxml}"
    module = resolve_module_dir()
    if module is None:
        return False, (
            "DaVinci Resolve Studio's scripting module was not found. "
            "Install Resolve Studio, or set RESOLVE_SCRIPT_API to its Developer/Scripting directory."
        )
    env = os.environ.copy()
    env["RESOLVE_MODULES"] = str(module)
    env["RESOLVE_FCPXML"] = str(fcpxml.resolve())
    lib = os.environ.get("RESOLVE_SCRIPT_LIB")
    if lib:
        env["RESOLVE_SCRIPT_LIB"] = lib
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _IMPORTER],
            capture_output=True, text=True, timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired:
        return False, "Resolve did not answer in time. The app was not left waiting on it. Is Studio running with a project open?"
    if proc.returncode == 0:
        line = (proc.stdout or "Imported.").strip().splitlines()
        return True, f"Sent to Resolve: {line[-1] if line else 'Imported.'}"
    err = (proc.stderr or proc.stdout or "import failed").strip().splitlines()
    return False, err[-1] if err else "import failed"
