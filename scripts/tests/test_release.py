import hashlib
import io
import tarfile
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import tempfile
from threading import Event
import unittest


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parents[1] / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


updater = load("updater", "update-passwall.py")
verify = load("verify", "verify-ax3000t.py")
collector = load("collector", "collect-ax3000t.py")


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / ".github").mkdir()
        self.now = datetime(2026, 10, 22, tzinfo=timezone.utc)
        self.commits = {name: str(index) * 40 for index, name in enumerate(updater.SOURCES, 1)}
        self.lock = self.root / ".github/passwall-upstream.json"
        self.lock.write_text(json.dumps({"checked_at": self.now.isoformat(), "commits": self.commits}))
        (self.root / "feeds.conf.default").write_text("".join(
            f"src-git {name} {updater.SOURCES[name][0]}^{self.commits[name]}\n"
            for name in updater.FEED_SOURCES
        ))
        (self.root / "config").write_text("stock profile\n")
        self.git("init", "-q")
        self.git("config", "user.name", "Release tests")
        self.git("config", "user.email", "tests@example.invalid")
        self.commit()

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True).strip()

    def commit(self):
        self.git("add", ".")
        self.git("commit", "-qm", "test state")

    def success(self):
        updater.record_success(self.git("rev-parse", "HEAD"), updater.fingerprint(self.root),
                               "test-release", "https://example.invalid/run", self.root)

    def test_failure_backoff_and_reset(self):
        cache = self.root / 'retry'
        for hours in (1, 3, 6, 12, 12):
            updater.retry_status(cache, 'one', True, self.now)
            due = self.now + timedelta(hours=hours)
            self.assertFalse(updater.retry_status(cache, 'one', now=due - timedelta(seconds=1)))
            self.assertTrue(updater.retry_status(cache, 'one', now=due))
            self.assertTrue(updater.retry_status(cache, 'two', now=self.now))
            self.now = due
        updater.retry_status(cache, 'two', True, self.now)
        self.assertTrue(updater.retry_status(cache, 'two', now=self.now + timedelta(hours=1)))

    def test_recover_only_matching_release(self):
        source = self.git("rev-parse", "HEAD")
        digest = updater.fingerprint(self.root)
        release = dict(target_commitish=source, tag_name="ax3000t-passwall-123-1",
                       body=f"- Source commit: {source}\n- Build fingerprint: {digest}\n- Build: https://example.invalid",
                       assets=[dict(name=name, size=1) for name in
                               ("fw-squashfs-factory.bin", "fw-squashfs-sysupgrade.bin", "sha256sums")])
        self.assertFalse(updater.recover_release(dict(release, draft=True), self.root))
        self.assertFalse(updater.recover_release(dict(release, assets=[]), self.root))
        self.assertTrue(updater.recover_release(release, self.root))
        self.assertFalse(updater.needs_build(self.root))
        (self.root / "config").write_text("new")
        self.commit()
        self.assertFalse(updater.recover_release(release, self.root))

    def test_unpublished_build_remains_pending_within_gate(self):
        def forbidden(*args):
            self.fail("Must not query upstream within 72 hours")
        self.assertFalse(updater.refresh(self.root, now=self.now + timedelta(hours=1), resolve=forbidden))
        self.assertTrue(updater.needs_build(self.root))

    def test_success_and_state_commits_do_not_rebuild(self):
        self.success()
        self.commit()
        self.assertFalse(updater.needs_build(self.root))
        updater.refresh(self.root, now=self.now + timedelta(hours=73),
                        resolve=lambda url, branch: next(self.commits[name] for name, src in updater.SOURCES.items() if src == (url, branch)))
        self.commit()
        self.assertFalse(updater.needs_build(self.root))

    def test_source_changes_require_release(self):
        self.success()
        (self.root / "config").write_text("updated stock profile\n")
        self.commit()
        self.assertTrue(updater.needs_build(self.root))

    def test_new_pins_require_release(self):
        self.success()
        self.assertTrue(updater.refresh(self.root, force=True, now=self.now,
                                        resolve=lambda *args: "a" * 40))
        self.assertTrue(updater.needs_build(self.root))

    def test_failed_upstream_does_not_advance_clock_or_feeds(self):
        before = self.lock.read_bytes(), (self.root / "feeds.conf.default").read_bytes()
        def fail(url, branch):
            if "packages" in url:
                raise RuntimeError("upstream unavailable")
            return "a" * 40
        with self.assertRaises(RuntimeError):
            updater.refresh(self.root, force=True, now=self.now, resolve=fail)
        self.assertEqual(before, (self.lock.read_bytes(), (self.root / "feeds.conf.default").read_bytes()))

    def test_each_base_feed_update_requires_release_and_pins_exact_commit(self):
        for interval, changed_name in enumerate(("packages", "luci", "routing", "telephony"), 1):
            with self.subTest(feed=changed_name):
                self.success()
                current = json.loads(self.lock.read_text())["commits"]
                expected = dict(current, **{changed_name: "a" * 40})
                def resolve(url, branch):
                    return next(expected[name] for name, source in updater.SOURCES.items()
                                if source == (url, branch))
                self.assertTrue(updater.refresh(self.root, now=self.now + timedelta(hours=73 * interval),
                                                resolve=resolve))
                self.assertTrue(updater.needs_build(self.root))
                feeds = (self.root / "feeds.conf.default").read_text().splitlines()
                for name in updater.FEED_SOURCES:
                    self.assertIn(f"src-git {name} {updater.SOURCES[name][0]}^{expected[name]}", feeds)
                self.assertEqual(json.loads(self.lock.read_text())["commits"], expected)

    def test_last_feed_failure_preserves_all_pins_and_check_time(self):
        before = self.lock.read_bytes(), (self.root / "feeds.conf.default").read_bytes()
        def resolve(url, branch):
            if (url, branch) == updater.SOURCES["telephony"]:
                raise RuntimeError("last feed unavailable")
            return "a" * 40
        with self.assertRaises(RuntimeError):
            updater.refresh(self.root, now=self.now + timedelta(hours=73), resolve=resolve)
        self.assertEqual(before, (self.lock.read_bytes(), (self.root / "feeds.conf.default").read_bytes()))

    def test_missing_feed_entry_does_not_partially_write_pins(self):
        feeds = self.root / "feeds.conf.default"
        feeds.write_text("\n".join(line for line in feeds.read_text().splitlines()
                                   if not line.startswith("src-git telephony ")) + "\n")
        before = self.lock.read_bytes(), feeds.read_bytes()
        with self.assertRaises(ValueError):
            updater.refresh(self.root, force=True, now=self.now, resolve=lambda *args: "a" * 40)
        self.assertEqual(before, (self.lock.read_bytes(), feeds.read_bytes()))

    def test_parallel_refresh_at_exact_boundary(self):
        ready = Event()

        def resolve(url, branch):
            if (url, branch) == updater.SOURCES['passwall_luci']:
                self.assertTrue(ready.wait(5), 'resolvers did not overlap')
            else:
                ready.set()
            return 'b' * 40

        deadline = self.now + timedelta(hours=72)
        self.assertFalse(updater.refresh(self.root, now=deadline - timedelta(seconds=1),
                                         resolve=lambda *args: self.fail('early refresh')))
        self.assertTrue(updater.refresh(self.root, now=deadline, resolve=resolve))
        self.assertEqual(list(json.loads(self.lock.read_text())['commits']), list(updater.SOURCES))

    def test_multiblock_image(self):
        target = self.make_assets()
        image = next(target.glob('*factory.bin'))
        image.write_bytes(b'x' * (2 * 1024 * 1024 + 1))
        collector.collect(self.root)
        sums = (self.root / 'firmware/sha256sums').read_text().splitlines()
        self.assertIn(f'{hashlib.sha256(image.read_bytes()).hexdigest()}  {image.name}', sums)

    def test_empty_image(self):
        next(self.make_assets().glob('*factory.bin')).write_bytes(b'')
        with self.assertRaises(ValueError):
            collector.collect(self.root)

    def test_duplicate_upgrade(self):
        target = self.make_assets()
        image = next(target.glob('*-an8855-squashfs-sysupgrade.bin'))
        (target / ('extra-' + image.name)).write_bytes(b'extra')
        with self.assertRaises(ValueError):
            collector.collect(self.root)

    def make_assets(self):
        target = self.root / "bin/targets/mediatek/filogic"
        target.mkdir(parents=True)
        for board in verify.BOARDS:
            for kind in ('factory', 'sysupgrade'):
                name = f'firmware-{board}-squashfs-{kind}.bin'
                (target / name).write_text(name)
        for name in ("firmware.manifest", "profiles.json", "passwall-upstream.json", "config.buildinfo"):
            (target / name).write_text(name)
        (self.root / "ax3000t.build.config").write_text("CONFIG_TARGET=y\n")
        return target

    def test_flat_assets_and_all_checksums(self):
        self.make_assets()
        collector.collect(self.root)
        output = self.root / "firmware"
        lines = (output / "sha256sums").read_text().splitlines()
        self.assertEqual(len(lines), 9)
        for line in lines:
            digest, name = line.split("  ", 1)
            self.assertEqual(digest, hashlib.sha256((output / name).read_bytes()).hexdigest())
        with self.assertRaises(FileExistsError):
            collector.collect(self.root)

    def test_missing_upgrade_image_blocks_publication(self):
        target = self.make_assets()
        next(target.glob("*-an8855-squashfs-sysupgrade.bin")).unlink()
        with self.assertRaises(ValueError):
            collector.collect(self.root)
        self.assertFalse((self.root / "firmware").exists())

    def test_stock_and_ubootmod_images_cannot_replace_mtkuboot(self):
        target = self.make_assets()
        next(target.glob("*-mtkuboot-squashfs-sysupgrade.bin")).unlink()
        for name in ("firmware-xiaomi_mi-router-ax3000t-squashfs-sysupgrade.bin",
                     "firmware-xiaomi_mi-router-ax3000t-ubootmod-sysupgrade.itb"):
            (target / name).write_text(name)
        with self.assertRaises(ValueError):
            collector.collect(self.root)
        self.assertFalse((self.root / "firmware").exists())


class VerificationTests(unittest.TestCase):
    def test_layout(self):
        layout = 'partition@600000 { label = "ubi"; reg = <0x600000 0x7000000>; };'
        verify.verify_layout(layout)
        with self.assertRaises(ValueError):
            verify.verify_layout(layout.replace('0x7000000', '0x6000000'))

    def test_images(self):
        with tempfile.TemporaryDirectory() as folder:
            board = verify.BOARDS[1]
            factory = Path(folder) / 'factory'
            upgrade = Path(folder) / 'upgrade'
            factory.write_bytes(b'UBI#'.ljust(131072, b'x'))
            metadata = dict(version=dict(board=board), supported_devices=[board.replace('_', ',')])
            with tarfile.open(upgrade, 'w') as tar:
                for name in ('CONTROL', 'kernel', 'root'):
                    member = tarfile.TarInfo('sysupgrade-' + board + '/' + name)
                    data = ('BOARD=' + board).encode()
                    member.size = len(data)
                    tar.addfile(member, io.BytesIO(data))
            verify.verify_images(factory, upgrade, metadata, board)
            with self.assertRaises(ValueError):
                generic_metadata = dict(metadata, supported_devices=[verify.BOARD.replace('_', ',')])
                verify.verify_images(factory, upgrade, generic_metadata, board)
            with self.assertRaises(ValueError):
                verify.verify_images(factory, factory, {}, board)
            factory.write_bytes(b'x' * 131072)
            with self.assertRaises(ValueError):
                verify.verify_images(factory, upgrade, metadata, board)

    def test_config_modules_and_conflicts(self):
        lines = ['CONFIG_' + key + '=y' for key in verify.OPTIONS]
        lines += ['CONFIG_PACKAGE_' + name + '=y' for name in verify.REQUIRED]
        lines += ['CONFIG_' + verify.DEVICE + board + '=y' for board in verify.BOARDS]
        verify.verify_config(lines + ['CONFIG_PACKAGE_kmod-mt7915e=m'])
        for conflict in ['PACKAGE_kmod-mt7915e=y', 'PACKAGE_samba4-server=m',
                         'PACKAGE_luci-ssl=y', 'PACKAGE_luci-app-passwall2=y',
                         'TARGET_DEVICE_mediatek_filogic_DEVICE_other=y']:
            with self.subTest(conflict=conflict), self.assertRaises(ValueError):
                verify.verify_config(lines + ['CONFIG_' + conflict])
        for required in ('CONFIG_SING_BOX_BUILD_QUIC=y', 'CONFIG_PACKAGE_luci-theme-argon=y', lines[-1]):
            with self.subTest(required=required), self.assertRaises(ValueError):
                verify.verify_config([line for line in lines if line != required])

    def test_manifest_versions_and_tls(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name, path in verify.RECIPES.items():
                (root / path).mkdir(parents=True)
                key = 'PKG_UPSTREAM_VERSION' if name == 'dnsmasq-full' else 'PKG_VERSION'
                (root / path / 'Makefile').write_text(key + ':=1\nPKG_RELEASE:=2\n')
            lines = [name + ' - 1-r2' for name in verify.REQUIRED]
            lines += ['libustream-openssl20201210 - 1-r2', 'dnsmasq-full - 1-r2']
            verify.verify_manifest(lines, root)
            for extra in ['libustream-wolfssl - 1', 'wireguard-tools - 1', 'samba4-server - 1']:
                with self.subTest(extra=extra), self.assertRaises(ValueError):
                    verify.verify_manifest(lines + [extra], root)
            with self.assertRaises(ValueError):
                verify.verify_manifest(lines[:-1] + ['dnsmasq-full - 1-r3'], root)


if __name__ == "__main__":
    unittest.main()
