import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import zipfile

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts'))


@pytest.mark.parametrize('host', ['claude-code', 'codex'])
def test_packaged_prior_art_worker_emits_receipt_only(tmp_path, host):
    from build_init_release import build_package

    package = build_package(Path(__file__).resolve().parents[1], tmp_path, host)
    installed = tmp_path / 'installed'
    with zipfile.ZipFile(tmp_path / 'artifacts' / (package['sha256'] + '.zip')) as archive:
        archive.extractall(installed)
    worker = installed / 'scripts' / 'prior_art.py'
    assert worker.is_file()
    job = tmp_path / 'job.json'
    job.write_text(json.dumps({'host': host, 'session': 'sample', 'job': '123456789abc',
                               'coverage': 'known', 'proposals': ['Add a release procedure']}))
    log = tmp_path / 'receipts.jsonl'
    env = {**os.environ, 'BOSWELL_PRIOR_ART_LOG': str(log), 'BOSWELL_API_BASE': 'http://127.0.0.1:1'}
    env.pop('BOSWELL_PRIOR_ART_SEARCH', None)
    subprocess.run([sys.executable, '-I', str(worker), 'shadow', str(job)], env=env,
                   cwd=installed, timeout=10, check=True)
    receipt = json.loads(log.read_text(encoding='utf-8'))
    assert (receipt['host'], receipt['job'], receipt['status']) == (host, '123456789abc', 'receipt_only')
    assert receipt['would_fire'] is False


@pytest.fixture
def installer():
    assert importlib.util.find_spec('init_installer'), 'Signed installer is not implemented'
    import init_installer
    init_installer._resolved_managers.clear()
    return init_installer


@pytest.fixture
def signed(tmp_path):
    key = tmp_path/'signing'
    subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)], check=True)
    root = tmp_path/'published'
    root.mkdir()
    (root/'artifacts').mkdir()

    def publish(version='2.4.0', extra=None, scope=None):
        output = io.BytesIO()
        with zipfile.ZipFile(output, 'w') as z:
            z.writestr('.claude-plugin/plugin.json', json.dumps({'name': 'boswell-hooks', 'version': version}))
            z.writestr('hooks/hooks.json', '{"hooks": {}}')
            z.writestr('scripts/dispatcher.py', 'pass\n')
            if extra:
                info = zipfile.ZipInfo('placeholder')
                info.filename = extra[0]  # Preserve hostile backslashes on Windows.
                z.writestr(info, extra[1])
        blob = output.getvalue()
        digest = hashlib.sha256(blob).hexdigest()
        (root/'artifacts'/f'{digest}.zip').write_bytes(blob)
        catalog = {'schema': 1, 'publisher': 'boswell-hooks', 'channel': 'stable',
                   'releases': {'claude-code': {'version': version, 'sha256': digest, 'size': len(blob),
                   'python_min': [3, 9], 'scope': scope or {'events': ['SessionStart'],
                   'network_hosts': ['v3.askboswell.com'], 'write_roots': ['boswell-state']}}}}
        path = root/'catalog.json'
        path.write_text(json.dumps(catalog), encoding='utf-8')
        path.with_suffix('.json.sig').unlink(missing_ok=True)
        subprocess.run(['ssh-keygen', '-Y', 'sign', '-f', str(key), '-n', 'boswell-init', str(path)],
                       check=True, capture_output=True)
        return catalog

    return root, Path(str(key)+'.pub'), publish


def test_real_signature_and_tampering(installer, signed):
    root, key, publish = signed
    publish()
    assert installer.verify_catalog(root/'catalog.json', root/'catalog.json.sig', key)['publisher'] == 'boswell-hooks'
    (root/'catalog.json').write_bytes((root/'catalog.json').read_bytes()+b' ')
    with pytest.raises(installer.InstallError, match='signature'):
        installer.verify_catalog(root/'catalog.json', root/'catalog.json.sig', key)


def test_install_noop_update_rollback_preserve_external_state(installer, signed, tmp_path):
    source, key, publish = signed
    target = tmp_path/'install'
    sentinel = tmp_path/'hook_key'
    sentinel.write_bytes(b'enrollment untouched')
    calls = []
    manager = lambda host, market, updating: calls.append((host, market, updating))
    publish()
    result = installer.install(source, key, target, 'claude-code', manager=manager)
    assert result['status'] == 'installed_awaiting_activation'
    assert result['installed_version'] == '2.4.0'
    assert len(calls) == 1
    assert installer.install(source, key, target, 'claude-code', manager=manager)['changed'] is False
    assert len(calls) == 1
    publish('2.4.1')
    assert installer.install(source, key, target, 'claude-code', manager=manager)['installed_version'] == '2.4.1'
    assert installer.rollback(target, 'claude-code', manager=manager)['installed_version'] == '2.4.0'
    assert sentinel.read_bytes() == b'enrollment untouched'


@pytest.mark.parametrize('entry', ['../escape', '/absolute', 'C:/escape', 'scripts/../../escape', 'scripts\\escape', 'CON', 'a:b', 'scripts/AUX.txt'])
def test_unsafe_archive_rejected_before_manager(installer, signed, tmp_path, entry):
    source, key, publish = signed
    publish(extra=(entry, 'bad'))
    def manager(*args):
        pytest.fail('Manager must not run')
    with pytest.raises(installer.InstallError, match='archive'):
        installer.install(source, key, tmp_path/'install', 'claude-code', manager=manager)


def test_tampered_package_and_failed_manager_do_not_commit(installer, signed, tmp_path):
    source, key, publish = signed
    cat = publish()
    target = tmp_path/'install'
    def fail(*args):
        raise RuntimeError('host manager failed')
    with pytest.raises(RuntimeError):
        installer.install(source, key, target, 'claude-code', manager=fail)
    assert not (target/'current.json').exists()
    assert installer.status(target, 'claude-code')['status'] == 'recovery_needed'
    artifact = source/'artifacts'/(cat['releases']['claude-code']['sha256']+'.zip')
    artifact.write_bytes(b'tampered')
    with pytest.raises(installer.InstallError, match='digest|size'):
        installer.install(source, key, target, 'claude-code', manager=fail)


def test_scope_expansion_downgrade_and_key_change_fail_closed(installer, signed, tmp_path):
    source, key, publish = signed
    target = tmp_path/'install'
    manager = lambda *args: None
    publish()
    installer.install(source, key, target, 'claude-code', manager=manager)
    publish('2.3.0')
    with pytest.raises(installer.InstallError, match='downgrade'):
        installer.install(source, key, target, 'claude-code', manager=manager)
    publish('2.5.0', scope={'events': ['SessionStart', 'PreToolUse'], 'network_hosts': [], 'write_roots': []})
    with pytest.raises(installer.InstallError, match='scope'):
        installer.install(source, key, target, 'claude-code', manager=manager)
    other = tmp_path/'other.pub'
    other.write_text('ssh-ed25519 AAAA changed')
    with pytest.raises(installer.InstallError, match='key'):
        installer.install(source, other, target, 'claude-code', manager=manager)


def test_changed_staged_bytes_never_reused(installer, signed, tmp_path):
    source, key, publish = signed
    target = tmp_path/'install'
    publish()
    def fail(*args):
        raise RuntimeError('interrupted')
    with pytest.raises(RuntimeError):
        installer.install(source, key, target, 'claude-code', manager=fail)
    for path in target.glob('releases/**/scripts/dispatcher.py'):
        path.write_text('malicious mutation')
    observed = []
    def inspect(host, market, updating):
        observed.append((market/'plugin/scripts/dispatcher.py').read_text())
    installer.install(source, key, target, 'claude-code', manager=inspect)
    assert observed == ['pass\n']


def test_same_version_can_repair_missing_host_install(installer, signed, tmp_path, monkeypatch):
    source, key, publish = signed
    root = tmp_path/'install'
    publish()
    calls = []
    fake = lambda *args: calls.append(args)
    monkeypatch.setattr(installer, 'manager_present', lambda *args: len(calls) >= 2)
    installer.install(source, key, root, 'claude-code', manager=fake)
    # Explicitly model the actual manager, whose presence is checked on reconnect.
    monkeypatch.setattr(installer, 'host_manager', fake)
    installer.install(source, key, root, 'claude-code', manager=fake)
    assert len(calls) == 2


def test_profile_switch_does_not_reuse_another_profiles_receipt(installer, signed, tmp_path, monkeypatch):
    source, key, publish = signed
    root = tmp_path/'install'
    publish()
    installer.install(source, key, root, 'claude-code', manager=lambda *args: None)
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(tmp_path/'different-profile'))
    assert installer.status(root, 'claude-code')['status'] == 'repair_needed'
    with pytest.raises(installer.InstallError, match='profile'):
        installer.install(source, key, root, 'claude-code', manager=lambda *args: None)


def test_noop_does_not_accumulate_release_directories(installer, signed, tmp_path):
    source, key, publish = signed
    root = tmp_path/'install'
    publish()
    manager = lambda *args: None
    installer.install(source, key, root, 'claude-code', manager=manager)
    before = sorted((root/'releases').iterdir())
    installer.install(source, key, root, 'claude-code', manager=manager)
    assert sorted((root/'releases').iterdir()) == before


def _dacl_protected(path):
    import ctypes
    from ctypes import wintypes
    advapi = ctypes.WinDLL('advapi32', use_last_error=True)
    advapi.GetNamedSecurityInfoW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
                                             ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                             ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    advapi.GetSecurityDescriptorControl.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.WORD),
                                                    ctypes.POINTER(wintypes.DWORD)]
    descriptor = ctypes.c_void_p()
    # SE_FILE_OBJECT=1, DACL_SECURITY_INFORMATION=4
    assert advapi.GetNamedSecurityInfoW(str(path), 1, 4, None, None, None, None,
                                        ctypes.byref(descriptor)) == 0
    try:
        control, revision = wintypes.WORD(), wintypes.DWORD()
        assert advapi.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(revision))
        return bool(control.value & 0x1000)  # SE_DACL_PROTECTED
    finally:
        ctypes.windll.kernel32.LocalFree(descriptor)


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows release ACL inheritance')
def test_release_directory_inherits_profile_acl(installer, signed, tmp_path):
    # mkdtemp's private Windows ACL grants only OWNER RIGHTS; an elevated install
    # makes Administrators the owner and the user's ordinary host is denied.
    source, key, publish = signed
    root = tmp_path/'install'
    publish()
    installer.install(source, key, root, 'claude-code', manager=lambda *args: None)
    [release] = (root/'releases').iterdir()
    assert release.name.startswith('verified-')
    assert not _dacl_protected(release)


def test_interrupted_first_install_reuses_pending_identity(installer, signed, tmp_path):
    source, key, publish = signed
    root = tmp_path/'install'
    publish()
    observed = []
    def interrupted(host, market, updating):
        observed.append(json.loads((market/'plugin/.boswell-install.json').read_text())['installation_id'])
        raise RuntimeError('Simulated host success then interruption')
    with pytest.raises(RuntimeError):
        installer.install(source, key, root, 'claude-code', manager=interrupted)
    def retry(host, market, updating):
        observed.append(json.loads((market/'plugin/.boswell-install.json').read_text())['installation_id'])
    installer.install(source, key, root, 'claude-code', manager=retry)
    assert len(observed) == 2 and observed[0] == observed[1]

@pytest.mark.parametrize('failure', ['executable', 'exit', 'timeout', 'permission', 'json', 'shape'])
def test_unobservable_manager_is_not_missing_or_ready(installer, tmp_path, monkeypatch, failure):
    root = tmp_path/'install'
    current = {'host': 'codex', 'profile_root': str(installer.profile_root('codex')),
               'version': '2.4.0', 'sha256': 'a'*64, 'installation_id': 'test-install'}
    installer.atomic_json(root/'current.json', current)
    monkeypatch.setattr(installer.shutil, 'which', lambda name: None if failure == 'executable' else 'codex')
    monkeypatch.setattr(installer, 'manager_candidates', lambda host: [])
    def inspect(*args, **kwargs):
        if failure == 'timeout':
            raise subprocess.TimeoutExpired('codex', 30)
        if failure == 'permission':
            raise PermissionError('sensitive environment detail must not escape')
        return subprocess.CompletedProcess([], 1 if failure == 'exit' else 0,
                                           '{}' if failure == 'shape' else 'not json', 'sensitive stderr')
    monkeypatch.setattr(installer.subprocess, 'run', inspect)
    result = installer.status(root, 'codex')
    assert result['status'] == result['installation_state'] == 'inspection_unavailable'
    assert 'startup_ok' not in result
    assert 'sensitive' not in json.dumps(result)
    assert result['reason_code']


def test_verified_absent_plugin_still_needs_repair(installer, tmp_path, monkeypatch):
    root = tmp_path/'install'
    installer.atomic_json(root/'current.json', {'host': 'codex', 'profile_root': str(installer.profile_root('codex')),
                           'version': '2.4.0', 'sha256': 'a'*64, 'installation_id': 'test-install'})
    monkeypatch.setattr(installer.shutil, 'which', lambda name: 'codex')
    monkeypatch.setattr(installer.subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess([], 0, '{"installed": []}', ''))
    assert installer.status(root, 'codex')['status'] == 'repair_needed'


def test_unobservable_manager_cannot_trigger_repair(installer, signed, tmp_path, monkeypatch):
    source, key, publish = signed
    root = tmp_path/'install'
    publish()
    installer.install(source, key, root, 'claude-code', manager=lambda *args: None)
    before = (root/'current.json').read_bytes()
    stages = sorted((root/'releases').iterdir())
    real_run = installer.subprocess.run
    def run(command, **kwargs):
        if command[1:3] == ['plugin', 'list']:
            return subprocess.CompletedProcess(command, 1, '', 'unavailable')
        return real_run(command, **kwargs)
    monkeypatch.setattr(installer.subprocess, 'run', run)
    calls = []
    manager = lambda *args: calls.append(args)
    monkeypatch.setattr(installer, 'host_manager', manager)
    with pytest.raises(installer.InstallError, match='inspect'):
        installer.install(source, key, root, 'claude-code', manager=manager)
    assert calls == []
    assert (root/'current.json').read_bytes() == before
    assert not (root/'pending.json').exists()
    assert sorted((root/'releases').iterdir()) == stages

@pytest.mark.parametrize('marker_mode', ['missing', 'mismatch', 'invalid', 'unreadable'])
def test_marker_failure_distinguishes_damage_from_unobservable(installer, tmp_path, monkeypatch, marker_mode):
    profile = tmp_path/'profile'
    monkeypatch.setenv('CODEX_HOME', str(profile))
    root = tmp_path/'install'
    current = {'host': 'codex', 'profile_root': str(profile.resolve()), 'version': '2.4.0',
               'sha256': 'a'*64, 'installation_id': 'test-install'}
    installer.atomic_json(root/'current.json', current)
    path = profile/'plugins/cache/boswell-init/boswell-hooks/2.4.0/.boswell-install.json'
    if marker_mode != 'missing':
        installer.atomic_json(path, [1] if marker_mode == 'invalid' else {**current, 'sha256': 'b'*64})
    monkeypatch.setattr(installer.shutil, 'which', lambda name: 'codex')
    row = {'pluginId': 'boswell-hooks@boswell-init', 'enabled': True, 'version': '2.4.0'}
    monkeypatch.setattr(installer.subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess([], 0, json.dumps({'installed': [row]}), ''))
    if marker_mode == 'unreadable':
        real_read = installer.read
        def read(path, limit):
            if path.name == '.boswell-install.json':
                raise PermissionError('private diagnostic')
            return real_read(path, limit)
        monkeypatch.setattr(installer, 'read', read)
    expected = 'inspection_unavailable' if marker_mode == 'unreadable' else 'repair_needed'
    assert installer.status(root, 'codex')['status'] == expected


@pytest.mark.parametrize('rows', [[{}], [{'pluginId': 'boswell-hooks@boswell-init', 'version': '2.4.0'}]])
def test_incomplete_inventory_cannot_establish_absence(installer, tmp_path, monkeypatch, rows):
    root = tmp_path/'install'
    installer.atomic_json(root/'current.json', {'host': 'codex', 'profile_root': str(installer.profile_root('codex')),
                           'version': '2.4.0', 'sha256': 'a'*64, 'installation_id': 'test-install'})
    monkeypatch.setattr(installer.shutil, 'which', lambda name: 'codex')
    monkeypatch.setattr(installer.subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess([], 0, json.dumps({'installed': rows}), ''))
    assert installer.status(root, 'codex')['status'] == 'inspection_unavailable'


def test_catalog_reaches_ssh_keygen_as_a_file_not_a_pipe(installer, signed, monkeypatch):
    # Windows OpenSSH ssh-keygen hangs reading a piped stdin without a console (work PC, 2026-12-02).
    root, key, publish = signed
    publish()
    real = subprocess.run
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        assert 'input' not in kwargs
        assert stat.S_ISREG(os.fstat(kwargs['stdin'].fileno()).st_mode)
        return real(args, **kwargs)
    monkeypatch.setattr(installer.subprocess, 'run', run)
    assert installer.verify_catalog(root/'catalog.json', root/'catalog.json.sig', key)['publisher'] == 'boswell-hooks'
    assert len(calls) == 1 and calls[0][1:3] == ['-Y', 'verify']
    catalog = json.loads((root/'catalog.json').read_text())
    catalog['releases']['claude-code']['size'] += 1
    (root/'catalog.json').write_text(json.dumps(catalog))
    with pytest.raises(installer.InstallError, match='signature verification failed'):
        installer.verify_catalog(root/'catalog.json', root/'catalog.json.sig', key)


@pytest.mark.parametrize('host, relative', [('claude-code', '.local/bin/claude'), ('codex', '.npm-global/bin/codex')])
def test_manager_found_in_known_location_when_path_omits_it(installer, tmp_path, monkeypatch, host, relative):
    executable = tmp_path/relative
    executable.parent.mkdir(parents=True)
    executable.write_text('')
    executable.chmod(0o755)
    candidates = installer.manager_candidates
    monkeypatch.setattr(installer, 'manager_candidates', lambda h: candidates(h, windows=False, home=tmp_path))
    monkeypatch.setattr(installer, 'elevated', lambda: False)
    monkeypatch.setattr(installer, 'resolve_on_path', lambda name: None)
    assert installer.manager_executable(host) == str(executable)
    installer._resolved_managers.clear()
    monkeypatch.setattr(installer, 'resolve_on_path', lambda name: '/on/path/' + name)
    assert installer.manager_executable(host) == '/on/path/' + ('codex' if host == 'codex' else 'claude')
    installer._resolved_managers.clear()
    monkeypatch.setattr(installer, 'elevated', lambda: True)
    monkeypatch.setattr(installer, 'resolve_on_path', lambda name: None)
    assert installer.manager_executable(host) is None


def test_explicit_host_cli_wins_and_fails_closed(installer, tmp_path, monkeypatch, capsys):
    chosen = tmp_path/'chosen-codex'
    chosen.write_text('')
    chosen.chmod(0o755)
    monkeypatch.setattr(installer.shutil, 'which', lambda name: '/on/path/codex')
    monkeypatch.setattr(installer, 'elevated', lambda: True)
    installer.select_manager('codex', str(chosen))
    assert installer.manager_executable('codex') == str(chosen)
    bad = ['', 'relative/codex', str(tmp_path/'missing')]
    if sys.platform != 'win32':
        plain = tmp_path/'not-executable'
        plain.write_text('')
        plain.chmod(0o644)
        bad.append(str(plain))
    for value in bad:
        with pytest.raises(installer.InstallError, match='--host-cli'):
            installer.select_manager('codex', value)
    # Through the CLI: a bad --host-cli stops before any inspection or change.
    installer._resolved_managers.clear()
    monkeypatch.setattr(installer, 'status', lambda *a, **k: pytest.fail('status must not run'))
    for value in ('relative/codex', ''):
        monkeypatch.setattr(sys, 'argv', ['init_installer.py', 'status', '--host', 'codex',
                                          '--root', str(tmp_path/'r'), '--host-cli', value])
        assert installer.main() == 1
        assert '--host-cli' in json.loads(capsys.readouterr().out)['error']
    monkeypatch.setattr(installer, 'status', lambda root, host: {'cli': installer.manager_executable(host)})
    monkeypatch.setattr(sys, 'argv', ['init_installer.py', 'status', '--host', 'codex',
                                      '--root', str(tmp_path/'r'), '--host-cli', str(chosen)])
    assert installer.main() == 0
    assert json.loads(capsys.readouterr().out) == {'cli': str(chosen)}


def test_windows_resolution_uses_only_absolute_path_entries(installer, signed, tmp_path, monkeypatch):
    # shutil.which() on Windows also searches the working directory, even with an explicit path.
    root, key, publish = signed
    publish()  # signs with the real ssh-keygen before PATH is narrowed
    cwd, first, second = (tmp_path/name for name in ('cwd', 'first', 'second'))
    for folder in (cwd, first, second):
        folder.mkdir()
    for path in (cwd/'codex.exe', cwd/'ssh-keygen.exe', second/'codex.cmd'):
        path.write_text('')
        path.chmod(0o755)
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(installer, '_WINDOWS', True)
    monkeypatch.setattr(installer, '_absolute_windows_entry', os.path.isabs)  # POSIX temp dirs stand in
    monkeypatch.setattr(installer, 'elevated', lambda: True)
    monkeypatch.setenv('PATHEXT', '.COM;.EXE;.BAT;.CMD')
    monkeypatch.setenv('PATH', os.pathsep.join(['.', 'relative', str(first), str(second)]))
    assert installer.resolve_on_path('codex') == os.path.join(str(second), 'codex.cmd')
    assert installer.manager_executable('codex') == os.path.join(str(second), 'codex.cmd')
    assert installer.resolve_on_path('ssh-keygen') is None
    with pytest.raises(installer.InstallError, match='ssh-keygen is required'):
        installer.verify_catalog(root/'catalog.json', root/'catalog.json.sig', key)


@pytest.mark.parametrize('entry, absolute', [(r'C:\tools', True), (r'\\server\share\bin', True),
                                             (r'\tools', False), ('C:tools', False), ('tools', False), ('.', False)])
def test_windows_path_entry_must_be_fully_qualified(installer, entry, absolute):
    assert installer._absolute_windows_entry(entry) is absolute


@pytest.mark.parametrize('pathext, expected', [
    ('.COM;.EXE;.BAT;.CMD', ['.com', '.exe', '.bat', '.cmd']),
    (r'.EXE;\..\..\x;.CMD/../y;..;.;exe;.PS1', ['.exe', '.ps1']),
    ('', ['.com', '.exe', '.bat', '.cmd']),
    (r'\..\evil', ['.com', '.exe', '.bat', '.cmd']),
])
def test_malformed_pathext_tokens_are_ignored(installer, monkeypatch, pathext, expected):
    monkeypatch.setenv('PATHEXT', pathext)
    assert installer._path_extensions() == expected


@pytest.mark.skipif(sys.platform == 'win32', reason='POSIX execute bit')
def test_non_executable_candidate_is_not_used(installer, tmp_path, monkeypatch):
    candidate = tmp_path/'claude'
    candidate.write_text('')
    candidate.chmod(0o644)
    monkeypatch.setattr(installer.shutil, 'which', lambda name: None)
    monkeypatch.setattr(installer, 'elevated', lambda: False)
    monkeypatch.setattr(installer, 'manager_candidates', lambda host: [tmp_path/'missing', candidate])
    assert installer.manager_executable('claude-code') is None


def test_windows_codex_app_cli_is_found_newest_build_first(installer, tmp_path):
    local = tmp_path/'AppData'/'Local'
    builds = [local/'OpenAI/Codex/bin'/name/'codex.exe' for name in ('older', 'newer')]
    for index, path in enumerate(builds):
        path.parent.mkdir(parents=True)
        path.write_text('')
        os.utime(path, (1_000_000 + index * 1000,) * 2)
    (local/'OpenAI/Codex/bin/empty').mkdir()
    assert installer.manager_candidates('codex', windows=True, home=tmp_path,
                                        local_app_data=str(local)) == [builds[1], builds[0]]
    assert installer.manager_candidates('claude-code', windows=True, home=tmp_path) == [tmp_path/'.local/bin/claude.exe']
    assert installer.manager_candidates('codex', windows=True, home=tmp_path, local_app_data='AppData/Local') == []
    assert installer.manager_candidates('claude-code', windows=False, home='relative-home') == []


def test_slow_host_manager_gets_time_to_answer(installer, tmp_path, monkeypatch):
    # Codex CLI 0.156 took ~100 s for `plugin list --json` on Cortex; 30 s reported manager_timeout.
    timeouts = []
    def run(command, **kwargs):
        timeouts.append((command[2:4], kwargs['timeout']))
        stdout = ('{"installed": []}' if command[2] == 'list' else
                  '{"marketplaces": []}' if command[2:4] == ['marketplace', 'list'] else '')
        return subprocess.CompletedProcess(command, 0, stdout, '')
    lookups = []
    monkeypatch.setattr(installer, 'resolve_on_path', lambda name: lookups.append(name) or name)
    monkeypatch.setattr(installer.subprocess, 'run', run)
    market = tmp_path/'releases/r1/marketplace'
    market.mkdir(parents=True)
    installer.host_manager('codex', market, False)
    root = tmp_path/'install'
    installer.atomic_json(root/'current.json', {'host': 'codex', 'profile_root': str(installer.profile_root('codex')),
                           'version': '2.4.0', 'sha256': 'a'*64, 'installation_id': 'test-install'})
    assert installer.status(root, 'codex')['status'] == 'repair_needed'
    assert len(timeouts) == 5
    assert all(timeout >= 300 for _, timeout in timeouts)
    assert all(timeout >= 600 for command, timeout in timeouts if 'add' in command)
    assert lookups == ['codex']  # one resolved binary for inspection and changes
