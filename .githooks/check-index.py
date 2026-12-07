"""Keep all wheel files out of the Git index, including force-added files."""
import subprocess

paths = subprocess.check_output(["git", "ls-files", "--cached", "-z"]).split(b"\0")
if any(path.lower().endswith(b".whl") for path in paths):
    raise SystemExit("Refusing a tracked wheel. Build into an ignored directory.")
