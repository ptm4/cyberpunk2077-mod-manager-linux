# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ptm4 and Samurai Mod Manager contributors
"""Engine tests. Everything runs in a temporary folder with a fake game; nothing real is touched.

Run from the project folder:  python3 -m unittest discover -s dev/tests -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from samurai_mm import doctor, engine  # noqa: E402

HAVE_UNPACKER = any(shutil.which(t) for t in ("7z", "7zz", "7za", "bsdtar"))


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="samurai-mm-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.steam = self.home / ".local/share/Steam"
        self.game = self.steam / "steamapps/common/Cyberpunk 2077"
        (self.game / "bin/x64").mkdir(parents=True)
        (self.game / "bin/x64/Cyberpunk2077.exe").write_bytes(b"MZ fake")
        self.set_build("1000")
        self.store = self.tmp / "store"
        self.dl = self.tmp / "dl"
        self.dl.mkdir()
        self.env = dict(os.environ, HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / ".config"),
                        PYTHONPATH=str(ROOT), SAMURAI_MM_ASSUME_GAME_CLOSED="1")

    def set_build(self, build):
        (self.steam / "steamapps/appmanifest_1091500.acf").write_text('"AppState"\n{\n\t"buildid"\t\t"%s"\n}\n' % build)

    def run_cli(self, *args, ok=True):
        r = subprocess.run([sys.executable, "-m", "samurai_mm", "--store", str(self.store), *args],
                           capture_output=True, text=True, env=self.env)
        if ok is not None:
            self.assertEqual(r.returncode == 0, ok, f"{args}: exit {r.returncode}\n{r.stdout}\n{r.stderr}")
        return r.stdout + r.stderr

    run_cli_with_python = run_cli       # sys.executable is an absolute path, so these also work with a replaced PATH

    def make_zip(self, name, files):
        p = self.dl / name
        with zipfile.ZipFile(p, "w") as z:
            for rel, data in files.items():
                z.writestr(rel, data)
        return p

    def game_files(self):
        return sorted(p.relative_to(self.game).as_posix() for p in self.game.rglob("*") if p.is_file())

    def mods(self):
        return {m["name"]: m for m in json.loads(self.run_cli("list", "--json"))}


@unittest.skipUnless(HAVE_UNPACKER, "needs 7z or bsdtar")
class EngineFlow(Sandbox):
    def setUp(self):
        super().setUp()
        self.run_cli("init")
        self.a = self.make_zip("Mod A-11-1-0-1700000000.zip", {"archive/pc/mod/a.archive": "aaa", "r6/scripts/a.reds": "x", "readme.txt": "hi"})
        self.b = self.make_zip("Mod B-22-2-1-1700000001.zip", {"archive/pc/mod/b.archive": "bbb"})

    def test_init_twice_refused(self):
        self.assertIn("already a mod store", self.run_cli("init", ok=False))

    def test_add_dry_run_changes_nothing(self):
        out = self.run_cli("add", str(self.a), "--dry-run")
        self.assertIn("would add 2 files", out)
        self.assertEqual(self.game_files(), ["bin/x64/Cyberpunk2077.exe"])
        self.assertEqual(self.mods(), {})

    def test_add_deploys_and_keeps_archive(self):
        out = self.run_cli("add", str(self.a))
        self.assertIn("verify: 2/2 identical", out)
        self.assertIn("archive/pc/mod/a.archive", self.game_files())
        self.assertNotIn("readme.txt", self.game_files())
        self.assertTrue((self.store / "archives" / self.a.name).is_file())
        m = self.mods()["Mod A-11-1-0-1700000000"]
        self.assertEqual((m["state"], m["files"], m["nexus_id"], m["version"]), ("deployed", 2, 11, "1.0"))

    def test_disable_enable_roundtrip(self):
        self.run_cli("add", str(self.a))
        self.run_cli("add", str(self.b))
        self.assertIn("disabled 'Mod A", self.run_cli("disable", "mod a"))
        self.assertEqual(self.game_files(), ["archive/pc/mod/b.archive", "bin/x64/Cyberpunk2077.exe"])
        self.assertEqual(self.mods()["Mod A-11-1-0-1700000000"]["state"], "disabled")
        self.assertTrue((self.store / "mods/Mod A-11-1-0-1700000000/archive/pc/mod/a.archive").is_file())
        self.run_cli("verify")            # disabled mods are not expected in the game
        self.run_cli("deploy")            # and deploy does not bring them back
        self.assertNotIn("archive/pc/mod/a.archive", self.game_files())
        self.assertIn("enabled 'Mod A", self.run_cli("enable", "mod a"))
        self.assertIn("r6/scripts/a.reds", self.game_files())
        self.assertEqual(self.mods()["Mod A-11-1-0-1700000000"]["state"], "deployed")
        self.run_cli("verify")

    def test_clash_refused_and_enable_checks_too(self):
        self.run_cli("add", str(self.a))
        clash = self.make_zip("Clash-33-1-1700000002.zip", {"archive/pc/mod/A.archive": "other"})
        self.assertIn("already installed by: Mod A", self.run_cli("add", str(clash), ok=False))
        self.run_cli("disable", "Mod A")
        self.run_cli("add", str(clash))
        self.assertIn("not enabling", self.run_cli("enable", "Mod A", ok=False))
        self.assertEqual(self.mods()["Mod A-11-1-0-1700000000"]["state"], "disabled")

    def test_foreign_file_not_overwritten(self):
        (self.game / "archive/pc/mod").mkdir(parents=True)
        (self.game / "archive/pc/mod/a.archive").write_text("by hand")
        self.assertIn("something else put there", self.run_cli("add", str(self.a), ok=False))
        self.assertEqual((self.game / "archive/pc/mod/a.archive").read_text(), "by hand")

    def test_case_insensitive_merge(self):
        (self.game / "Archive/PC/Mod").mkdir(parents=True)
        self.run_cli("add", str(self.a))
        self.assertIn("Archive/PC/Mod/a.archive", self.game_files())
        self.assertFalse((self.game / "archive").exists())

    def test_replace_and_remove(self):
        self.run_cli("add", str(self.a))
        new = self.make_zip("Mod A-11-1-1-1700000009.zip", {"archive/pc/mod/a.archive": "v2", "archive/pc/mod/a2.archive": "more"})
        self.assertIn("already in the store", self.run_cli("add", str(new), "--name", "Mod A-11-1-0-1700000000", ok=False))
        self.run_cli("add", str(new), "--replace", "--name", "Mod A-11-1-0-1700000000")
        self.assertEqual((self.game / "archive/pc/mod/a.archive").read_text(), "v2")
        self.assertNotIn("r6/scripts/a.reds", self.game_files())
        self.assertIn("dry run", self.run_cli("remove", "Mod A", "--dry-run"))
        self.run_cli("remove", "Mod A")
        self.assertEqual(self.game_files(), ["bin/x64/Cyberpunk2077.exe"])
        self.assertEqual(self.mods(), {})
        self.assertEqual(len(list((self.store / "removed").iterdir())), 2)

    def test_update_replaces_the_old_version(self):
        self.run_cli("add", str(self.a))
        new = self.make_zip("Mod A-11-1-1-1700000009.zip", {"archive/pc/mod/a.archive": "v2", "archive/pc/mod/a2.archive": "more"})
        self.assertIn("already installed by: Mod A-11-1-0", self.run_cli("add", str(new), ok=False))
        out = self.run_cli("add", str(new), "--update", "Mod A-11-1-0-1700000000", "--dry-run")
        self.assertIn("replacing 'Mod A-11-1-0-1700000000'", out)
        self.assertEqual(list(self.mods()), ["Mod A-11-1-0-1700000000"])
        self.run_cli("add", str(new), "--update", "Mod A-11-1-0-1700000000")
        self.assertEqual(list(self.mods()), ["Mod A-11-1-1-1700000009"])
        self.assertEqual(self.mods()["Mod A-11-1-1-1700000009"]["version"], "1.1")
        self.assertEqual((self.game / "archive/pc/mod/a.archive").read_text(), "v2")
        self.assertNotIn("r6/scripts/a.reds", self.game_files())
        self.run_cli("verify")

    def test_sorting_and_install_time(self):
        big = self.make_zip("Zeta Big-33-1-0-1700000003.zip", {"archive/pc/mod/z.archive": "z" * 5000})
        self.run_cli("add", str(self.b))
        man = json.loads((self.store / "manifest.json").read_text())
        man["added"]["Mod B-22-2-1-1700000001"] = 1000.0            # long ago
        (self.store / "manifest.json").write_text(json.dumps(man))
        self.run_cli("add", str(self.a))
        self.run_cli("add", str(big))
        names = lambda *args: [m["name"].split("-")[0] for m in json.loads(self.run_cli("list", "--json", *args))]  # noqa: E731
        self.assertEqual(names(), ["Mod A", "Mod B", "Zeta Big"])
        self.assertEqual(names("--sort", "size"), ["Zeta Big", "Mod A", "Mod B"])
        self.assertEqual(names("--sort", "recent"), ["Zeta Big", "Mod A", "Mod B"])
        newer = self.make_zip("Mod B-22-2-2-1700000008.zip", {"archive/pc/mod/b.archive": "b2"})
        self.run_cli("add", str(newer), "--update", "Mod B-22-2-1-1700000001")
        self.assertEqual(names("--sort", "recent")[0], "Mod B")      # an update counts as just installed
        added = json.loads((self.store / "manifest.json").read_text())["added"]
        self.assertNotIn("Mod B-22-2-1-1700000001", added)
        self.assertIn("installed: ", self.run_cli("info", "Mod B"))
        self.assertIn(" KB  Zeta Big", self.run_cli("list", "--sort", "size"))
        self.run_cli("remove", "Zeta")
        self.assertNotIn("Zeta Big-33-1-0-1700000003", json.loads((self.store / "manifest.json").read_text())["added"])

    def test_install_time_falls_back_to_the_folder_date(self):
        self.run_cli("add", str(self.a))
        man = json.loads((self.store / "manifest.json").read_text())
        del man["added"]                                              # a store from before install times were recorded
        (self.store / "manifest.json").write_text(json.dumps(man))
        os.utime(self.store / "mods/Mod A-11-1-0-1700000000", (1700000000, 1700000000))
        self.assertEqual(self.mods()["Mod A-11-1-0-1700000000"]["added"], 1700000000.0)

    def test_files_changed_while_playing_are_kept(self):
        """A mod that writes its settings into a file it shipped must not lose them when mods are taken out or put back."""
        mod = self.make_zip("Cet Mod-9-1-0-1700000000.zip", {"bin/x64/plugins/cyber_engine_tweaks/mods/demo/init.lua": "-- mod",
                                                             "bin/x64/plugins/cyber_engine_tweaks/mods/demo/config.json": "defaults"})
        self.run_cli("add", str(mod))
        cfg = self.game / "bin/x64/plugins/cyber_engine_tweaks/mods/demo/config.json"
        kept = lambda: sorted(p.read_text() for p in (self.store / "backups" / "changed").rglob("config.json"))  # noqa: E731
        cfg.write_text("my settings 1")
        out = self.run_cli("undeploy")
        self.assertIn("1 file had been changed since it was installed", out)
        self.assertEqual(kept(), ["my settings 1"])
        self.assertNotIn("had been changed", self.run_cli("deploy"))          # nothing in the game to lose this time
        cfg.write_text("my settings 2")
        self.assertIn("had been changed", self.run_cli("deploy"))              # putting mods back over a changed file
        self.assertEqual(cfg.read_text(), "defaults")
        cfg.write_text("my settings 3")
        self.assertIn("had been changed", self.run_cli("disable", "Cet Mod"))
        self.run_cli("enable", "Cet Mod")
        cfg.write_text("my settings 4")
        self.assertIn("had been changed", self.run_cli("remove", "Cet Mod"))
        self.assertEqual(kept(), ["my settings 1", "my settings 2", "my settings 3", "my settings 4"])

    def test_remove_disabled_mod(self):
        self.run_cli("add", str(self.a))
        self.run_cli("disable", "Mod A")
        self.run_cli("remove", "Mod A")
        self.assertEqual(self.mods(), {})

    def test_undeploy_and_deploy(self):
        self.run_cli("add", str(self.a))
        self.assertIn("would remove 2 files", self.run_cli("undeploy", "--dry-run"))
        self.run_cli("undeploy")
        self.assertEqual(self.game_files(), ["bin/x64/Cyberpunk2077.exe"])
        self.assertIn("2 missing", self.run_cli("verify", ok=False))
        self.assertIn("would place 2 files", self.run_cli("deploy", "--dry-run"))
        self.run_cli("deploy")
        self.run_cli("verify")

    def test_game_update_blocks_until_accepted(self):
        self.run_cli("add", str(self.a))
        self.set_build("2000")
        self.assertIn("game was updated", self.run_cli("deploy", ok=False))
        self.assertIn("fail", [c["status"] for c in json.loads(self.run_cli("doctor", "--json")) if c["id"] == "build"])
        self.assertIn("recorded game build 2000", self.run_cli("accept-build"))
        self.run_cli("deploy")

    def test_variant_archive_refused(self):
        v = self.make_zip("Variants.zip", {"Pack/Red/red.archive": "r", "Pack/Blue/blue.archive": "b"})
        self.assertIn("cannot tell where", self.run_cli("add", str(v), ok=False))
        f = self.make_zip("Fomod.zip", {"fomod/ModuleConfig.xml": "<config/>", "A/a.archive": "a"})
        self.assertIn("installer with choices", self.run_cli("add", str(f), ok=False))

    def test_doctor_requirements_and_launch_options(self):
        self.run_cli("add", str(self.a))
        checks = {c["id"]: c for c in json.loads(self.run_cli("doctor", "--json"))}
        self.assertEqual(checks["fw:redscript"]["status"], "fail")      # a.reds needs redscript
        self.assertEqual(checks["fw:ArchiveXL"]["status"], "info")
        self.assertEqual(checks["unmanaged"]["status"], "ok")
        # install fake RED4ext + CET by hand: frameworks present, launch options and runtimes missing
        for rel in ("red4ext/RED4ext.dll", "bin/x64/winmm.dll", "bin/x64/version.dll", "bin/x64/plugins/cyber_engine_tweaks.asi"):
            (self.game / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.game / rel).write_text("x")
        pfx = self.steam / "steamapps/compatdata/1091500/pfx"
        pfx.mkdir(parents=True)
        checks = {c["id"]: c for c in json.loads(self.run_cli("doctor", "--json"))}
        self.assertEqual(checks["launch"]["status"], "warn")
        self.assertEqual(checks["runtimes"]["status"], "warn")
        self.assertIn("protontricks 1091500 -q vcrun2022 d3dcompiler_47", checks["runtimes"]["fix"])
        self.assertEqual(checks["runtimes"]["steps"][-1]["action"], {"type": "run", "label": "Install the runtimes", "args": ["runtimes"]})
        self.assertEqual([s["action"]["type"] for s in checks["launch"]["steps"] if s["action"]], ["copy", "steam"])
        self.assertEqual(checks["launch"]["steps"][0]["action"]["text"], 'WINEDLLOVERRIDES="winmm,version=n,b" %command%')
        self.assertEqual(checks["launch"]["steps"][1]["action"]["url"], "steam://gameproperties/1091500")
        (pfx / "winetricks.log").write_text("vcrun2022\nd3dcompiler_47\n")
        cfg = self.steam / "userdata/1/config/localconfig.vdf"
        cfg.parent.mkdir(parents=True)
        cfg.write_text('"UserLocalConfigStore"\n{\n\t"Software"\n\t{\n\t\t"apps"\n\t\t{\n\t\t\t"1091500"\n\t\t\t{\n'
                       '\t\t\t\t"LaunchOptions"\t\t"WINEDLLOVERRIDES=\\"winmm,version=n,b\\" %command% --launcher-skip"\n\t\t\t}\n\t\t}\n\t}\n}\n')
        checks = {c["id"]: c for c in json.loads(self.run_cli("doctor", "--json"))}
        self.assertEqual(checks["launch"]["status"], "ok")
        self.assertEqual(checks["runtimes"]["status"], "ok")
        self.assertEqual(checks["fw:RED4ext"]["status"], "ok")

    def test_doctor_reports_unmanaged_files(self):
        (self.game / "archive/pc/mod").mkdir(parents=True)
        (self.game / "archive/pc/mod/handmade.archive").write_text("x")
        checks = {c["id"]: c for c in json.loads(self.run_cli("doctor", "--json"))}
        self.assertEqual(checks["unmanaged"]["status"], "warn")

    def test_older_tool_still_reads_the_store(self):
        old = Path(os.environ.get("SAMURAI_MM_OLD_TOOL", "/nonexistent"))     # the script this engine grew out of
        if not old.is_file():
            self.skipTest("set SAMURAI_MM_OLD_TOOL to the original cp2077-mods.py to run this")
        self.run_cli("add", str(self.a))
        self.run_cli("add", str(self.b))
        self.run_cli("disable", "Mod B")
        r = subprocess.run([sys.executable, str(old), "--store", str(self.store), "--game", str(self.game), "list"],
                           capture_output=True, text=True, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Mod A", r.stdout)
        self.assertNotIn("Mod B", r.stdout)
        r = subprocess.run([sys.executable, str(old), "--store", str(self.store), "--game", str(self.game), "verify"],
                           capture_output=True, text=True, env=self.env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mods()["Mod B-22-2-1-1700000001"]["state"], "disabled")   # the old tool kept our data


@unittest.skipUnless(HAVE_UNPACKER, "needs 7z or bsdtar")
class RunningGame(Sandbox):
    def test_changes_refused_while_game_runs(self):
        self.run_cli("init")
        mod = self.make_zip("Mod A-11-1-0-1700000000.zip", {"archive/pc/mod/a.archive": "aaa"})
        self.run_cli("add", str(mod))
        fake = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "Z:\\fake\\bin\\x64\\Cyberpunk2077.exe"])
        self.addCleanup(fake.wait)
        self.addCleanup(fake.kill)
        self.env.pop("SAMURAI_MM_ASSUME_GAME_CLOSED")
        for args in (["disable", "Mod A"], ["remove", "Mod A"], ["undeploy"], ["deploy"]):
            self.assertIn("the game is running", self.run_cli(*args, ok=False))
        self.assertIn("would place 1 files", self.run_cli("deploy", "--dry-run"))
        self.assertIn("archive/pc/mod/a.archive", self.game_files())
        self.run_cli("list")
        self.run_cli("doctor", ok=None)


class NoStore(Sandbox):
    def test_status_and_doctor_without_store(self):
        st = json.loads(self.run_cli("status", "--json"))
        self.assertFalse(st["has_store"])
        self.assertEqual(st["game"], str(self.game))
        self.assertIn("Run `init`", self.run_cli("list", ok=False))
        checks = {c["id"]: c for c in json.loads(self.run_cli("doctor", "--json"))}
        self.assertEqual(checks["store"]["status"], "warn")

    def test_game_not_found(self):
        shutil.rmtree(self.game)
        checks = json.loads(self.run_cli("doctor", "--json"))
        self.assertEqual((checks[0]["id"], checks[0]["status"]), ("game", "fail"))
        self.assertIn("game folder not found", self.run_cli("init", ok=False))


class Launch(Sandbox):
    """The game is started through the user's own Steam command, never through the desktop's steam:// link handler."""

    def fake_steam(self, name="steam"):
        bindir = self.tmp / "bin"
        bindir.mkdir(exist_ok=True)
        log = self.tmp / "steam-was-run.txt"
        exe = bindir / name
        exe.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{log}"\nprintf "PYTHONPATH=%s\\n" "${{PYTHONPATH:-unset}}" >> "{log}"\n')
        exe.chmod(0o755)
        return bindir, log

    def test_command_uses_the_steam_program(self):
        bindir, _ = self.fake_steam()
        with unittest.mock.patch.dict(os.environ, {"PATH": str(bindir), "HOME": str(self.home)}):
            self.assertEqual(engine.steam_launch_command(self.game), [str(bindir / "steam"), "steam://rungameid/1091500"])
            flat = self.home / ".var/app/com.valvesoftware.Steam/.local/share/Steam/steamapps/common/Cyberpunk 2077"
            self.assertEqual(engine.steam_launch_command(flat)[0], str(bindir / "steam"))       # no flatpak command here
        with unittest.mock.patch.dict(os.environ, {"PATH": str(self.tmp / "empty"), "HOME": str(self.home)}):
            self.assertIsNone(engine.steam_launch_command(self.game))
            with self.assertRaises(OSError):
                engine.launch_game(self.game)

    def test_flatpak_steam_is_used_for_a_flatpak_install(self):
        bindir, _ = self.fake_steam("flatpak")
        flat = self.home / ".var/app/com.valvesoftware.Steam/.local/share/Steam/steamapps/common/Cyberpunk 2077"
        with unittest.mock.patch.dict(os.environ, {"PATH": str(bindir), "HOME": str(self.home)}):
            self.assertEqual(engine.steam_launch_command(flat),
                             ["flatpak", "run", "com.valvesoftware.Steam", "steam://rungameid/1091500"])

    def test_launch_runs_steam_with_a_clean_environment(self):
        bindir, log = self.fake_steam()
        with unittest.mock.patch.dict(os.environ, {"PATH": str(bindir) + ":/usr/bin:/bin", "PYTHONPATH": "/somewhere/ours"}):
            cmd = engine.launch_game(self.game)
        self.assertEqual(cmd[1], "steam://rungameid/1091500")
        for _ in range(50):
            if log.is_file() and "PYTHONPATH" in log.read_text():
                break
            time.sleep(0.1)
        self.assertEqual(log.read_text().splitlines(), ["steam://rungameid/1091500", "PYTHONPATH=unset"])


class GuidedSetup(Sandbox):
    """The health check does not just name what is missing: each entry carries the steps to fix it."""

    def os_release(self, text):
        f = self.tmp / "os-release"
        f.write_text(text)
        self.env["SAMURAI_MM_OS_RELEASE"] = str(f)
        return unittest.mock.patch.dict(os.environ, {"SAMURAI_MM_OS_RELEASE": str(f)})

    def checks(self):
        return {c["id"]: c for c in json.loads(self.run_cli("doctor", "--json", ok=None))}

    def test_package_commands_per_distribution(self):
        for text, family, cmd in (('ID=cachyos\nID_LIKE=arch\n', "arch", "sudo pacman -S --needed 7zip"),
                                  ('ID="linuxmint"\nID_LIKE="ubuntu debian"\n', "debian", "sudo apt install 7zip"),
                                  ("ID=fedora\n", "fedora", "sudo dnf install p7zip p7zip-plugins"),
                                  ('ID="opensuse-tumbleweed"\nID_LIKE="opensuse suse"\n', "suse", "sudo zypper install 7zip"),
                                  ("ID=void\n", None, None)):
            with self.os_release(text):
                self.assertEqual(doctor.distro_family(), family, text)
                self.assertEqual(doctor.package_command("7zip"), cmd, text)

    def test_missing_framework_has_download_and_install_steps(self):
        self.run_cli("init")
        c = self.checks()
        red = c["fw:RED4ext"]
        self.assertEqual(red["status"], "info")
        kinds = [(s["action"] or {}).get("type") for s in red["steps"]]
        self.assertEqual(kinds, ["url", "install", None])
        self.assertEqual(red["steps"][0]["action"]["url"], "https://www.nexusmods.com/cyberpunk2077/mods/2380?tab=files")
        self.assertEqual(red["steps"][1]["action"]["nexus_id"], 2380)
        self.assertIn("Install RED4ext first", c["fw:ArchiveXL"]["steps"][0]["text"])
        out = self.run_cli("doctor", ok=None)
        self.assertIn("1. Open its Nexus page", out)
        self.assertIn("https://www.nexusmods.com/cyberpunk2077/mods/2380?tab=files", out)

    def test_store_and_game_steps(self):
        self.assertEqual(self.checks()["store"]["steps"][0]["action"]["args"], ["init"])
        shutil.rmtree(self.game)
        self.assertEqual(self.checks()["game"]["steps"][1]["action"], {"type": "tab", "label": "Open Settings", "tab": "settings"})

    def test_launch_options_keep_what_the_user_had(self):
        f = doctor.launch_options_wanted
        self.assertEqual(f(None, ["winmm"]), 'WINEDLLOVERRIDES="winmm=n,b" %command%')
        self.assertEqual(f("PROTON_LOG=1 %command% --launcher-skip", ["winmm", "version"]),
                         'WINEDLLOVERRIDES="winmm,version=n,b" PROTON_LOG=1 %command% --launcher-skip')
        self.assertEqual(f("--launcher-skip", ["version"]), 'WINEDLLOVERRIDES="version=n,b" %command% --launcher-skip')
        self.assertEqual(f('WINEDLLOVERRIDES="winmm=n,b" %command%', ["winmm", "version"]), 'WINEDLLOVERRIDES="winmm,version=n,b" %command%')

    def loaders_and_prefix(self):
        for rel in ("red4ext/RED4ext.dll", "bin/x64/winmm.dll"):
            (self.game / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.game / rel).write_text("x")
        pfx = self.steam / "steamapps/compatdata/1091500/pfx"
        pfx.mkdir(parents=True)
        return pfx

    def fake_protontricks(self, pfx, works=True):
        bindir = self.tmp / "bin"
        bindir.mkdir(exist_ok=True)
        exe = bindir / "protontricks"
        record = f'shift; shift; for v in "$@"; do echo "$v" >> "{pfx}/winetricks.log"; done' if works else "exit 3"
        exe.write_text(f'#!/bin/sh\necho "fake protontricks $*"\n{record}\n')
        exe.chmod(0o755)
        self.env["PATH"] = str(bindir) + ":/usr/bin:/bin"

    def test_runtimes_command(self):
        self.run_cli("init")
        pfx = self.loaders_and_prefix()
        self.env["PATH"] = "/nonexistent"
        self.env["SAMURAI_MM_OS_RELEASE"] = "/nonexistent"
        run = lambda *args, ok=True: self.run_cli_with_python("runtimes", *args, ok=ok)  # noqa: E731
        self.assertIn("Protontricks is not installed", run(ok=False))
        self.fake_protontricks(pfx)
        self.assertIn("dry run: would run:", run("--dry-run"))
        self.assertFalse((pfx / "winetricks.log").exists())
        out = run()
        self.assertIn("fake protontricks 1091500 -q vcrun2022 d3dcompiler_47", out)
        self.assertIn("installed the runtimes: vcrun2022, d3dcompiler_47", out)
        self.assertIn("already installed", run())
        self.assertEqual(self.checks()["runtimes"]["status"], "ok")

    def test_runtimes_command_reports_failure(self):
        self.run_cli("init")
        pfx = self.loaders_and_prefix()
        self.fake_protontricks(pfx, works=False)
        out = self.run_cli_with_python("runtimes", ok=False)
        self.assertIn("still not installed: vcrun2022, d3dcompiler_47", out)
        self.assertNotIn("Traceback", out)

    def test_terminal_command(self):
        bindir = self.tmp / "tbin"
        bindir.mkdir()
        (bindir / "konsole").write_text("#!/bin/sh\n")
        (bindir / "konsole").chmod(0o755)
        with unittest.mock.patch.dict(os.environ, {"PATH": str(bindir)}):
            cmd = engine.terminal_command("sudo pacman -S --needed 7zip")
        self.assertEqual(cmd[:4], [str(bindir / "konsole"), "-e", "sh", "-c"])
        self.assertTrue(cmd[4].startswith("sudo pacman -S --needed 7zip; status=$?"))
        with unittest.mock.patch.dict(os.environ, {"PATH": str(self.tmp / "none")}):
            self.assertIsNone(engine.terminal_command("true"))


class Parsing(unittest.TestCase):
    def test_mod_names(self):
        cases = {
            "ArchiveXL 4198 1.28.1 2026-10-27T17-59Z 4rpqrKKT3": ("ArchiveXL", 4198, "1.28.1"),
            "Mod Settings v0.2.27 for 2.50 4885 0.2.27 2026-10-26T22-14Z cB3xB00IB": ("Mod Settings v0.2.27 for 2.50", 4885, "0.2.27"),
            "HUD Fixes-4011-1-15-0-1775904244": ("HUD Fixes", 4011, "1.15.0"),
            "judy-romancable-with-v-male-24961-0-1-0-1760303888": ("judy-romancable-with-v-male", 24961, "0.1.0"),
            "vehiclehandling_v1.3-210-v1-3-1726943022": ("vehiclehandling_v1.3", 210, "v1.3"),
            "Outrun Waves 93.7 - Radio Mod-5808-1-1-3-1715903376": ("Outrun Waves 93.7 - Radio Mod", 5808, "1.1.3"),
            "My own folder": ("My own folder", None, None),
        }
        for name, want in cases.items():
            got = engine.parse_mod_name(name)
            self.assertEqual((got["title"], got["nexus_id"], got["version"]), want, name)

    def test_dll_overrides(self):
        f = doctor.native_overrides
        self.assertEqual(f('A=1 WINEDLLOVERRIDES="winmm,version=n,b" %command%'), {"winmm", "version"})
        self.assertEqual(f("WINEDLLOVERRIDES=winmm=n,b;version=b %command%"), {"winmm"})
        self.assertEqual(f("PROTON_LOG=1 %command%"), set())
        self.assertEqual(f(None), set())

    def test_vdf_blocks(self):
        text = '"apps"\n{\n"1091500"\n{\n"x" "a{b"\n"LaunchOptions" "foo"\n"n"\n{\n}\n}\n"2"\n{\n}\n}'
        blocks = list(doctor.vdf_app_blocks(text, "1091500"))
        self.assertEqual(len(blocks), 1)
        self.assertIn('"LaunchOptions" "foo"', blocks[0])
        self.assertNotIn('"2"', blocks[0])


if __name__ == "__main__":
    unittest.main()
