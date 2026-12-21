"""Generate two synthetic Git fixtures with byte-stable commits."""
import os
from pathlib import Path
import subprocess

FILES = {
    "indexed": {
        "worker.py": """def recover(queue, retry):
    # Observe the state before deciding whether to schedule a retry.
    if not retry or not queue:
        return False
    queue.schedule()
    return True
""",
        "policy.txt": "Proposal: retry a nonempty queue.\nStatus: draft.\n",
        "adopted.txt": "Decision: retry a nonempty queue only when enabled.\nStatus: adopted.\n",
        "version-a.txt": "timeout=5\n",
        "version-b.txt": "timeout=5\n",
    },
    "supplement": {
        "release.txt": "The sample rollout was cancelled. No rollout result exists.\n",
    },
}


def create(root):
    root.mkdir()
    for name, files in FILES.items():
        directory = root / name
        directory.mkdir()
        env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
                   GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
                   GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid",
                   GIT_AUTHOR_DATE="2000-01-01T00:00:00Z", GIT_COMMITTER_DATE="2000-01-01T00:00:00Z")
        env = {k: v for k, v in env.items() if not k.startswith("GIT_") or k in {
            "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
            "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE",
        }}
        def git(*args):
            return subprocess.check_output(["git", "-C", str(directory), *args], env=env, text=True).strip()
        git("init", "--quiet", "--template=", "--object-format=sha1", "-b", "main")
        for path, content in files.items():
            (directory / path).write_bytes(content.encode("utf-8"))
            (directory / path).chmod(0o644)
        git("add", "--all")
        git("commit", "--quiet", "-m", "Synthetic evidence fixture")
        print(name, git("rev-parse", "HEAD"))


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    create(parser.parse_args().destination)
