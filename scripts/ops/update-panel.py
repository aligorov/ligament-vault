"""Update the controller checkout without replacing local changes."""

import argparse
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def fast_forward(repo, ref):
    def git(*args, check=True, capture=False, timeout=None):
        return subprocess.run(
            ["git", "--literal-pathspecs", "-C", str(repo), *args],
            check=check, stdout=subprocess.PIPE if capture else None, timeout=timeout,
        )

    def revision(refname):
        return git("rev-parse", "--verify", "--end-of-options", f"{refname}^{{commit}}",
                   capture=True).stdout.decode().strip()

    def changed(*revisions):
        paths = git("diff", "--name-only", "--no-renames", "-z", *revisions, "--", capture=True).stdout
        return {os.fsdecode(path) for path in paths.split(b"\0") if path}

    def stash_tip():
        return git("rev-parse", "--verify", "--quiet", "refs/stash", check=False, capture=True).stdout

    gitdir = Path(os.fsdecode(git("rev-parse", "--absolute-git-dir", capture=True).stdout.rstrip(b"\n")))
    with (gitdir / "ligament-panel-update.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Обновление панели уже выполняется.") from exc

        if ref is None:
            git("fetch", "--quiet", "origin", "main", timeout=60)
            ref = "FETCH_HEAD"
        base, target = revision("HEAD"), revision(ref)
        if base == target:
            print(f"Панель уже на версии {base[:12]}.", flush=True)
            return
        if git("merge-base", "--is-ancestor", base, target, check=False).returncode:
            raise ValueError("Версию панели можно обновить только без слияния веток: локальная история отличается.")
        if changed("--cached"):
            raise ValueError("В индексе есть подготовленные изменения. Завершите их перед обновлением панели.")

        # Git's autostash can report conflicts after moving HEAD. Detect them on
        # overlapping files first, including patches already present in the release.
        for path in sorted(changed(base, target) & changed(base)):
            if git("diff", "--quiet", target, "--", path, check=False).returncode == 0:
                continue
            original = git("cat-file", "blob", f"{base}:{path}", capture=True, check=False)
            incoming = git("cat-file", "blob", f"{target}:{path}", capture=True, check=False)
            local = repo / path
            if not original.returncode and not incoming.returncode and local.is_file() and not local.is_symlink():
                with tempfile.TemporaryDirectory(prefix="ligament-panel-update.") as scratch:
                    before, after = Path(scratch) / "base", Path(scratch) / "incoming"
                    before.write_bytes(original.stdout)
                    after.write_bytes(incoming.stdout)
                    result = git("merge-file", "-p", "--", str(local), str(before), str(after),
                                 check=False, capture=True)
                if result.returncode == 0:
                    continue
            raise ValueError(f"Локальная правка конфликтует с обновлением панели: {path!r}.")

        previous_stash = stash_tip()
        git("merge", "--ff-only", "--autostash", "--no-overwrite-ignore", target)
        if git("ls-files", "-u", capture=True).stdout or stash_tip() != previous_stash:
            raise ValueError("Git сохранил локальные правки в stash. Проверьте git status перед перезапуском панели.")
        print(f"Панель обновлена до {target[:12]}.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--ref")
    args = parser.parse_args()
    repo = (args.repo or Path(__file__).resolve().parents[2]).resolve()
    try:
        fast_forward(repo, args.ref)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Обновление панели остановлено: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
