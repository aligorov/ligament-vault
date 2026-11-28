from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


UPDATER = Path(__file__).resolve().parents[1] / "scripts" / "ops" / "update-panel.py"
PANEL_BASE = (
    "initial panel\n"
    "route overview\n"
    "route health\n"
    "route settings\n"
    "render summary\n"
    "render nodes\n"
    "render links\n"
    "initial footer\n"
)
PANEL_HOTFIX = PANEL_BASE.replace("initial panel", "corrected panel")
PANEL_RELEASE = PANEL_HOTFIX.replace("initial footer", "release footer")


class PanelUpdateTest(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.repo = Path(fixture.name)
        self.git("init", "--quiet", "--initial-branch=main")
        for key, value in (
            ("user.name", "Panel Update Test"),
            ("user.email", "panel-update@example.test"),
            ("commit.gpgsign", "false"),
            ("core.hooksPath", str(self.repo / ".git" / "disabled-hooks")),
        ):
            self.git("config", key, value)
        self.write("panel.txt", PANEL_BASE)
        self.write("local.txt", "initial site config\n")
        self.git("add", "panel.txt", "local.txt")
        self.git("commit", "--quiet", "-m", "Install panel")
        self.initial = self.git("rev-parse", "HEAD")
        self.initial_index = self.git("write-tree")

        self.git("switch", "--quiet", "-c", "release")
        self.write("panel.txt", PANEL_RELEASE)
        self.write("release.txt", "new release file\n")
        self.git("add", "panel.txt", "release.txt")
        self.git("commit", "--quiet", "-m", "Release corrected panel")
        self.release = self.git("rev-parse", "HEAD")
        self.git("switch", "--quiet", "main")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).rstrip("\n")

    def write(self, name, text):
        (self.repo / name).write_text(text, encoding="utf-8")

    def read(self, name):
        return (self.repo / name).read_text(encoding="utf-8")

    def run_update(self):
        return subprocess.run(
            [sys.executable, str(UPDATER), "--repo", str(self.repo), "--ref", "release"],
            cwd=self.repo,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_matches_existing_hotfix_and_preserves_unrelated_edits(self):
        self.write("panel.txt", PANEL_RELEASE)
        self.write("local.txt", "custom site config\n")
        self.write("control.sqlite3", "controller database fixture\n")

        result = self.run_update()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.release)
        self.assertEqual(self.read("panel.txt"), PANEL_RELEASE)
        self.assertEqual(self.read("release.txt"), "new release file\n")
        self.assertEqual(self.read("local.txt"), "custom site config\n")
        self.assertEqual(self.read("control.sqlite3"), "controller database fixture\n")
        self.assertEqual(self.git("write-tree"), self.git("rev-parse", "release^{tree}"))
        self.assertFalse(self.git("status", "--porcelain", "--", "panel.txt"))

    def test_release_adds_nonoverlapping_changes_to_existing_hotfix(self):
        self.write("panel.txt", PANEL_HOTFIX)

        result = self.run_update()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.release)
        self.assertEqual(self.read("panel.txt"), PANEL_RELEASE)
        self.assertFalse(self.git("status", "--porcelain", "--", "panel.txt"))

    def test_conflicting_tracked_edit_leaves_checkout_untouched(self):
        conflicting = PANEL_BASE.replace("initial panel", "different controller hotfix")
        self.write("panel.txt", conflicting)
        self.write("local.txt", "custom site config\n")
        status = self.git("status", "--porcelain")

        result = self.run_update()

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.initial)
        self.assertEqual(self.git("write-tree"), self.initial_index)
        self.assertEqual(self.git("status", "--porcelain"), status)
        self.assertEqual(self.read("panel.txt"), conflicting)
        self.assertEqual(self.read("local.txt"), "custom site config\n")

    def test_staged_edit_is_not_consumed_even_if_it_matches_release(self):
        self.write("panel.txt", PANEL_RELEASE)
        self.git("add", "panel.txt")
        staged = self.git("write-tree")
        status = self.git("status", "--porcelain")

        result = self.run_update()

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.initial)
        self.assertEqual(self.git("write-tree"), staged)
        self.assertEqual(self.git("status", "--porcelain"), status)
        self.assertEqual(self.read("panel.txt"), PANEL_RELEASE)

    def test_incoming_path_never_overwrites_untracked_file(self):
        self.write("release.txt", "controller data not in Git\n")

        result = self.run_update()

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.initial)
        self.assertEqual(self.read("release.txt"), "controller data not in Git\n")
