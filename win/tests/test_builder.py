"""Library, GUI queue, setup and release checks. No game data, keys or network required."""
import hashlib
import importlib.util
from importlib.machinery import SourceFileLoader
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import zipfile

WIN = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(WIN), str(WIN.parent / 'scripts')]
import library
import package_windows
import setup_windows
import updates


class Builder(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / 'library.json'
        self.lib = library.Library(self.path)
        self.base = self.root / 'Base [0100000000000000].nsp'
        self.update = self.root / 'Update [0100000000000800] [v65536].nsp'

    def test_persistent_snapshot_and_history(self):
        game = self.lib.remember(library.selection([self.update, self.base], {'mods_enabled': False, 'keys': 'private'}))
        self.assertEqual(game['title_id'], '0100000000000000')
        self.assertEqual(game['version'], 'v65536')
        self.assertEqual(game['id'], library.key([self.base, self.update]))
        self.lib.enqueue(game)
        game['options']['mods_enabled'] = True
        self.lib.save()
        lib = library.Library(self.path)
        self.assertNotIn('private', self.path.read_text())
        self.assertFalse(lib.queue[0]['options']['mods_enabled'])
        with self.assertRaises(ValueError): lib.enqueue(game)
        lib.finish(lib.queue[0], 'Ready', 70, [], 'output.ipa', queued=True)
        lib.finish(game, 'Failed', 1, [])
        self.assertEqual(lib.estimate(game['id'], 20), 50)
        self.assertFalse(lib.queue)
        self.assertTrue(lib.games[game['id']]['options']['mods_enabled'])
        self.assertFalse(lib.history[1]['options']['mods_enabled'])

    def test_selection_and_output_conflicts(self):
        for files in ([self.base, 'other.nup'], [self.base, 'other [0100000000001000].nsp'],
                      [self.base, self.root / 'other' / self.base.name]):
            with self.assertRaises(ValueError): library.selection(files, {})
        opts = {'out': str(self.root / 'custom.ipa')}
        self.lib.enqueue(library.selection([self.base], opts))
        with self.assertRaises(ValueError): self.lib.enqueue(library.selection(['other.nup'], opts))

    def test_staged_copy_reuse_and_protection(self):
        self.base.write_bytes(b'old')
        self.update.touch()
        with mock.patch.object(os, 'link', side_effect=OSError):
            folder, copied = library.stage_folder([self.base])
            self.assertEqual(copied, [self.base.name])
            self.assertEqual(library.stage_folder([self.base]), (folder, []))
            self.base.write_bytes(b'new')
            os.utime(self.base, (1234567890, 1234567890))
            library.stage_folder([self.base])
            target = folder / self.base.name
            self.assertEqual(target.read_bytes(), b'new')
            target.write_bytes(b'unrelated file')
            with self.assertRaises(OSError): library.stage_folder([self.base])
            self.assertEqual(target.read_bytes(), b'unrelated file')
        self.assertEqual(library.stage_folder([self.base, self.update]), (self.root, None))

    def test_cache_allowlist_and_busy_database(self):
        game = library.selection([self.base], {})
        game['build'] = str(self.root / (game['title_id'] + '_build'))
        db = Path(game['build']) / 'shader/cache/cas-abcdef012345.db'
        obj = self.root / 'build/obj/file-123456abcdef.o'
        for p in (db, obj):
            p.parent.mkdir(parents=True)
            p.touch()
        self.base.touch()
        wal = Path(str(db) + '-wal')
        wal.touch()
        library.clear_cache([game], [obj, db, self.base], self.root)
        self.assertFalse(obj.exists())
        self.assertTrue(db.exists() and self.base.exists())
        wal.unlink()
        library.clear_cache([game], [db], self.root)
        self.assertFalse(db.exists())

    def test_setup_groups_tools_and_excludes_apple(self):
        rows = [dict(name=n, ok=False) for n in ('LLVM clang (20+)', 'ld64.lld (LLVM Mach-O linker)',
                                                 'iPhoneOS SDK', 'python module PIL')]
        commands = list(setup_windows.plan(rows))
        self.assertEqual(len(commands), 2)
        self.assertIn('pillow', commands[0])
        self.assertIn('LLVM.LLVM', commands[1])

    def test_dependency_drive_letter_spaces_and_missing_file(self):
        import build_app
        header = self.root / 'some header.h'
        header.touch()
        obj = self.root / 'code.o'
        obj.touch()
        escaped = str(header).replace(' ', '\\ ')
        obj.with_suffix('.d').write_text(f'C:/cache/code.o: {escaped}\n')
        self.assertFalse(build_app.dep_newer(obj, {}))
        header.unlink()
        self.assertTrue(build_app.dep_newer(obj, {}))

    def test_metal_cache_edit_corruption_and_sdk_invalidation(self):
        script = WIN.parent / 'dm/gfx/tools/host_msl.py'
        sources = [self.root / name for name in ('one.metal', 'two.metal')]
        for src in sources: src.write_text(src.stem)
        output, cache = self.root / 'generated.h', self.root / 'cache'
        compiled = []
        sdk = 'v1'
        def xcrun(cmd, **kwargs):
            if '-o' in cmd:
                src = Path(cmd[-1])
                compiled.append(src)
                Path(cmd[cmd.index('-o') + 1]).write_bytes(b'MTLB' + src.read_bytes())
            text = sdk if cmd[-1] == '--show-sdk-build-version' else 'test'
            return subprocess.CompletedProcess(cmd, 0, stdout=text)
        def build():
            compiled.clear()
            argv = [str(script), '--sdk', 'iphoneos', str(output), *map(str, sources)]
            with mock.patch.object(sys, 'argv', argv), mock.patch.object(subprocess, 'run', xcrun), \
                 mock.patch.dict(os.environ, NXW_HOST_MSL_CACHE=str(cache)):
                runpy.run_path(str(script))
        build()
        self.assertCountEqual(compiled, sources)
        sources[0].write_text('edited')
        build()
        self.assertEqual(compiled, sources[:1])
        expected = output.read_bytes()
        output.unlink()
        for p in cache.glob('*.metalcache'):
            if p.read_bytes().endswith(b'MTLBtwo'): p.write_bytes(b'bad')
        build()
        self.assertEqual(compiled, sources[1:])
        self.assertEqual(output.read_bytes(), expected)
        sdk = 'v2'
        build()
        self.assertCountEqual(compiled, sources)

    def test_release_archive_and_portable_checksum(self):
        tag = 'win-v2.3.4'
        with mock.patch.object(package_windows, 'files', return_value=['Setup-Windows.bat']):
            package_windows.package(tag, self.root)
        archive = self.root / f'NXNative-{tag}.zip'
        with zipfile.ZipFile(archive) as z:
            self.assertEqual(z.read(f'{archive.stem}/win/VERSION'), (tag + '\n').encode())
            self.assertIn(f'{archive.stem}/Setup-Windows.bat', z.namelist())
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.assertEqual(archive.with_suffix('.zip.sha256').read_bytes(),
                         f'{digest}  {archive.name}\n'.encode('ascii'))

    def test_update_channels(self):
        releases = [{'tag_name': 'win-v2.10.0'}, {'tag_name': 'win-v3.0.0', 'prerelease': True},
                    {'tag_name': 'v9.0.0'}, {'tag_name': 'win-v2.9.9'}]
        with mock.patch.object(updates, 'installed', return_value='win-v2.9.0'), mock.patch.object(updates, 'fetch', return_value=releases):
            self.assertTrue(updates.check()[1].endswith('/win-v2.10.0'))
        with mock.patch.object(updates, 'installed', return_value='a' * 40), mock.patch.object(updates, 'fetch', return_value={'ahead_by': 0}):
            self.assertEqual(updates.check()[1], '')

    @unittest.skipUnless(os.name == 'nt' or os.environ.get('DISPLAY'), 'Tk requires a display')
    def test_gui_queue_survives_failure_and_pauses_on_cancel(self):
        spec = importlib.util.spec_from_loader('gui_test', SourceFileLoader('gui_test', str(WIN / 'gui.pyw')))
        gui = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gui)
        gui.STATE, gui.SETTINGS = self.root, self.root / 'settings.json'
        library.save(gui.SETTINGS, {'check_updates': False})
        gui.App._doctor = lambda app: None
        gui.enable_file_drop = lambda *a: None
        app = gui.App()
        self.addCleanup(app.destroy)
        app.withdraw()
        jobs = []
        for i in range(4):
            path = self.root / f'Example{i}.nup'
            path.touch()
            app._new_game()
            app.files = [str(path)]
            app.mods_enabled_var.set(bool(i))
            app.achievements_var.set(not i)
            app._remember(True)
            jobs.append(app.library.queue[-1])
        release = threading.Event()
        self.addCleanup(release.set)
        def fake_process(*args, **kwargs):
            i = len(envs)
            envs.append(kwargs['env'])
            proc = mock.Mock()
            proc.stdout = [json.dumps(dict(ev='stage_end', name='Compile', elapsed=2, ok=bool(i))),
                           json.dumps(dict(ev='say', msg='done: game.ipa' if i else '[RED] compile failed'))]
            proc.wait.return_value = 0 if i else 1
            if i == 2: proc.wait.side_effect = lambda: int(release.wait(10))
            return proc
        envs = []
        with mock.patch.object(gui.subprocess, 'Popen', side_effect=fake_process):
            app.running_queue = True
            app._next()
            deadline = time.monotonic() + 5
            while len(envs) < 3 and time.monotonic() < deadline:
                app.update()
                if len(envs) >= 3: break
                time.sleep(.01)
            self.assertEqual([h['status'] for h in app.library.history], ['Ready', 'Failed'])
            self.assertEqual(app.library.history[1]['error'], 'compile failed')
            self.assertEqual([e['NXW_MODS_ENABLED'] for e in envs[:2]], ['0', '1'])
            self.assertEqual([e['NXW_ACHIEVEMENTS'] for e in envs[:2]], ['1', '0'])
            self.assertEqual(app.current['id'], jobs[2]['id'])
            app.proc.poll.return_value = None
            with mock.patch.object(gui.subprocess, 'run'), mock.patch.object(os, 'getpgid', create=True), mock.patch.object(os, 'killpg', create=True):
                app._cancel()
            release.set()
            while len(app.library.history) < 3 and time.monotonic() < deadline:
                app.update()
                time.sleep(.01)
            self.assertFalse(app.running_queue)
            self.assertEqual(app.library.history[0]['status'], 'Cancelled')
            self.assertEqual(app.library.queue, jobs[3:])

    def test_gui_no_mouse_only_controls_or_hidden_focus_rings(self):
        src = (WIN / 'gui.pyw').read_text(encoding='utf-8')
        self.assertNotIn('<Button-1>', src)
        self.assertNotIn('<ButtonRelease-1>', src)
        for line in src.splitlines():
            if 'tk.Checkbutton(' in line or 'tk.Listbox(' in line:
                self.assertNotIn('highlightthickness=0', line)

    @unittest.skipUnless(os.name == 'nt' or os.environ.get('DISPLAY'), 'Tk requires a display')
    def test_gui_ttk_widgets_keyboard_navigation_and_dialogs(self):
        import tkinter as tk
        from tkinter import ttk
        spec = importlib.util.spec_from_loader('gui_a11y_test', SourceFileLoader('gui_a11y_test', str(WIN / 'gui.pyw')))
        gui = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gui)
        gui.STATE, gui.SETTINGS = self.root, self.root / 'settings.json'
        library.save(gui.SETTINGS, {'check_updates': False})
        gui.App._doctor = lambda app: None
        gui.enable_file_drop = lambda *a: None
        app = gui.App()
        self.addCleanup(app.destroy)
        app.geometry('860x520+0+0')
        app.update()

        # Native ttk inheritance for shared and inline controls
        self.assertIsInstance(app.pill, ttk.Button)
        self.assertIsInstance(app.drop, ttk.Button)
        self.assertIsInstance(app.queue_link, ttk.Button)
        self.assertIsInstance(app.btn, ttk.Frame)
        self.assertIsInstance(app.btn.button, ttk.Button)
        self.assertIsInstance(app.btn.progress, ttk.Progressbar)
        for tl in (*app.tiles, *app.iml_tiles):
            self.assertIsInstance(tl, ttk.Radiobutton)

        # Disabled -> ready -> running -> done BuildButton states
        self.assertIn('disabled', app.btn.button.state())
        nsp = self.root / 'Sample [010015100B514000][v0].nsp'
        nsp.write_bytes(b'0' * 1024)
        keys = self.root / 'prod.keys'
        keys.write_text('k=0\n', encoding='utf-8')
        app.files = [str(nsp)]
        app.keys = str(keys)
        app._refresh()
        app.update()
        self.assertNotIn('disabled', app.btn.button.state())

        # Per-file remove control is a ttk.Button labeled "Remove"
        remove_btns = []
        def _walk(w):
            for c in w.winfo_children():
                if isinstance(c, ttk.Button) and c.cget('text') == 'Remove':
                    remove_btns.append(c)
                _walk(c)
        _walk(app.rows)
        self.assertEqual(len(remove_btns), 1)

        # Arrow keys switch Choice radio tiles and keep shared BooleanVar synced
        self.assertFalse(app.split)
        app.tiles[0]._step(1)
        self.assertTrue(app.split)
        self.assertTrue(app.split_var.get())
        app.tiles[1]._step(-1)
        self.assertFalse(app.split)
        self.assertFalse(app.split_var.get())

        self.assertTrue(app.iml)
        app.iml_tiles[0]._step(1)
        self.assertFalse(app.iml)
        self.assertFalse(app.iml_var.get())

        # Running state shows native ttk.Progressbar and readable status text
        app.btn.set('running', 'Building the app', 0.5)
        app.update()
        self.assertEqual(app.btn.progress_lbl.cget('text'), 'Building the app')
        self.assertEqual(app.btn.pct_lbl.cget('text'), '50%')
        self.assertAlmostEqual(float(app.btn.progress.cget('value')), 50.0)

        # Advanced checkbuttons have visible focus rings (highlightthickness=2, highlightcolor=PINK)
        app._toggle_adv()
        app.update()
        cbs = []
        def _find_cbs(w):
            for c in w.winfo_children():
                if isinstance(c, tk.Checkbutton):
                    cbs.append(c)
                _find_cbs(c)
        _find_cbs(app.adv)
        self.assertEqual(len(cbs), 4)
        for cb in cbs:
            self.assertEqual(int(cb.cget('highlightthickness')), 2)
            self.assertEqual(cb.cget('highlightcolor'), gui.PINK)

        # Focus-into-view scrolls canvas when focusing a lower widget
        app._canvas.yview_moveto(0.0)
        app.update()
        app._scroll_into_view(cbs[-1])
        self.assertGreater(app._canvas.yview()[0], 0.0)

        # Dialogs bind Escape and _cache Listbox has visible focus indicator
        app.pill.focus_set()
        app._open_doctor()
        app.update()
        self.assertTrue(app._doctor_win.winfo_exists())
        app._doctor_win.event_generate('<Escape>')
        app.update()
        self.assertFalse(app._doctor_win.winfo_exists())

        app._cache()
        app.update()
        cache_wins = [w for w in app.winfo_children() if isinstance(w, tk.Toplevel) and w.title() == 'Build cache']
        self.assertEqual(len(cache_wins), 1)
        listboxes = [c for c in cache_wins[0].winfo_children() if isinstance(c, tk.Listbox)]
        self.assertEqual(len(listboxes), 1)
        self.assertEqual(int(listboxes[0].cget('highlightthickness')), 2)
        self.assertEqual(listboxes[0].cget('highlightcolor'), gui.PINK)
        cache_wins[0].event_generate('<Escape>')
        app.update()
        self.assertFalse(cache_wins[0].winfo_exists())

        app._browse('Library')
        app.update()
        self.assertTrue(app.browser.winfo_exists())
        app.browser.event_generate('<Escape>')
        app.update()
        self.assertFalse(app.browser.winfo_exists())

        # Remove button removes the file when invoked
        remove_btns.clear()
        _walk(app.rows)
        self.assertEqual(len(remove_btns), 1)
        remove_btns[0].invoke()
        self.assertEqual(app.files, [])

