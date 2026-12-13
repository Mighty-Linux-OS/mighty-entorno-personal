#!/usr/bin/python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""User-owned portable backup. No root, network, automatic overwrite or shell."""
import argparse
import getpass
import errno
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import tarfile
import tempfile
import uuid

from operations import atomic_write, checkpoint, locked_home, publish, sync_directory, write_record

CATEGORIES = ('ssh', 'gpg-pass', 'conda', 'config', 'fonts', 'gnome')
CONFIGS = ['.bashrc', '.bash_aliases', '.bashaliases', '.bash_functions', '.bashfunctions',
           '.profile', '.condarc', '.gitconfig', '.gitignore_global', '.nanorc', '.tmux.conf',
           '.config/git', '.config/bash', '.inputrc', '.config/tmux', '.config/nano', '.config/starship.toml',
           '.config/ulauncher', '.config/zed', '.config/VSCodium/User', '.config/codium/User',
           '.config/geany', '.config/meld', '.config/gtk-3.0', '.config/gtk-4.0',
           '.config/fontconfig', '.config/mighty', '.hidden', '.local/share/ulauncher/extensions',
           '.var/app/org.kde.krita/config/kritarc',
           '.var/app/org.kde.okular/config/okularrc']
GNOME = ('/org/gnome/desktop/', '/org/gnome/shell/', '/org/gnome/terminal/',
         '/org/gnome/TextEditor/', '/org/gnome/nautilus/')
SKIP = {'Cache', 'Caches', 'cache', 'GPUCache', '__pycache__', 'SingletonLock',
        'SingletonCookie', 'SingletonSocket', 'lock', 'logs'}


CINNAMON = ('/org/cinnamon/desktop/', '/org/cinnamon/settings-daemon/', '/org/nemo/')
PORTABLE_KEYS = {
    'interface': {'clock-show-date', 'clock-show-seconds', 'clock-format', 'font-name',
                  'monospace-font-name', 'text-scaling-factor', 'cursor-size', 'cursor-theme'},
    'background': {'picture-uri', 'picture-options', 'primary-color', 'secondary-color'},
    'peripherals/mouse': {'left-handed', 'natural-scroll', 'speed'},
    'peripherals/touchpad': {'tap-to-click', 'natural-scroll', 'speed'},
    'wm/keybindings': {'close', 'maximize', 'minimize', 'show-desktop', 'switch-windows',
                       'switch-to-workspace-left', 'switch-to-workspace-right'},
}


def desktop_name():
    desktops = os.environ.get('XDG_CURRENT_DESKTOP', '').lower().split(':')
    return 'cinnamon' if any(item in ('cinnamon', 'x-cinnamon') for item in desktops) else 'gnome'


def desktop_roots(name):
    return CINNAMON if name == 'cinnamon' else GNOME


def source_desktop(directory):
    marker = directory / 'desktop.txt'
    if not marker.exists():
        return 'gnome'
    name = marker.read_text().strip()
    if name not in ('gnome', 'cinnamon'):
        raise ValueError('Unknown source desktop')
    return name


def selection(categories):
    categories = set(categories)
    if not categories or not categories <= set(CATEGORIES):
        raise ValueError('Select at least one known category')
    return categories


def safe_relative(name):
    p = PurePosixPath(name)
    if not name or p.is_absolute() or '..' in p.parts or str(p) != name or '\\' in name:
        raise ValueError('Unsafe relative path')
    return p


def inside(home, relative):
    safe_relative(relative)
    dest = home / relative
    if dest.is_symlink() or any(p.is_symlink() for p in dest.parents):
        raise ValueError('Symbolic links must be handled explicitly: ' + relative)
    if not dest.resolve().is_relative_to(home.resolve()):
        raise ValueError('Path escapes home')
    return dest


def user_location(home, variable, default):
    """Honor per-user locations inside the selected home, without crossing accounts."""
    home = Path(home).resolve()
    value = os.environ.get(variable) if home == Path.home().resolve() else None
    path = Path(value).expanduser() if value else home / default
    if not path.is_absolute():
        raise ValueError(variable + ' must be an absolute path')
    if not path.is_relative_to(home):
        raise ValueError(variable + ' is outside the selected home; use an explicit separate backup for that location')
    relative = path.relative_to(home).as_posix()
    return inside(home, relative)


def destination_name(home, name):
    for default, variable in (('.config', 'XDG_CONFIG_HOME'),
                              ('.local/share', 'XDG_DATA_HOME'),
                              ('.password-store', 'PASSWORD_STORE_DIR')):
        if name == default or name.startswith(default + '/'):
            target = user_location(home, variable, default) / name[len(default):].lstrip('/')
            return target.relative_to(home).as_posix()
    return name


def inventory(home, categories, extra=(), paths=None):
    home = Path(home).resolve()
    categories = selection(categories)
    roots = []
    if 'ssh' in categories: roots += [('ssh', name) for name in ('.ssh','.config/ssh')]
    if 'gpg-pass' in categories: roots.append(('gpg-pass', '.password-store'))
    if 'config' in categories: roots += [('config', p) for p in CONFIGS]
    if 'fonts' in categories: roots += [('fonts', p) for p in ('.fonts', '.local/share/fonts')]
    if extra and 'config' not in categories: raise ValueError('Extra paths require config category')
    for name in extra:
        safe_relative(name)
        if not name.startswith('.config/'):
            raise ValueError('Extra configuration paths must be under .config/')
        roots.append(('config', name))
    files, skipped = {}, []
    def visit(category, path, logical):
        checkpoint('inventory')
        rel = logical.as_posix()
        if path.name in SKIP: return
        if path.is_symlink():
            skipped.append(rel + ' (symlink; not followed)'); return
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            for child in sorted(path.iterdir()): visit(category, child, logical / child.name)
        elif stat.S_ISREG(mode):
            files[rel] = {'category': category, 'mode': stat.S_IMODE(mode), 'bytes': path.stat().st_size,
                          'source': path.relative_to(home).as_posix()}
        else: skipped.append(rel + ' (special file; not copied)')
    for category, rel in roots:
        actual = destination_name(home, rel)
        path = home / actual
        # Reject linked ancestors too; ~/.config can itself be a link.
        try: inside(home, actual)
        except ValueError:
            skipped.append(rel + ' (linked path; not followed)'); continue
        if path.exists(): visit(category, path, PurePosixPath(rel))
    if paths is not None:
        wanted = [str(safe_relative(name)) for name in paths]
        unknown = [name for name in wanted if not any(file == name or file.startswith(name + '/') for file in files)]
        if unknown: raise ValueError('Selected files are missing or outside the selected categories: ' + ', '.join(unknown))
        files = {name: meta for name, meta in files.items()
                 if any(name == prefix or name.startswith(prefix + '/') for prefix in wanted)}
    return {'files': files, 'skipped': skipped,
            'bytes': sum(item['bytes'] for item in files.values()),
            'categories_present': sorted({item['category'] for item in files.values()}),
            'metadata_categories': sorted(categories & {'conda', 'gnome', 'gpg-pass'}),
            'scope_notes': ['Only recognised Flatpak preference files are included',
                            'Downloaded Amanuensis engines and recorded audio are excluded']}



def file_groups(inv):
    """Group selectable regular files by recognised application/root, never contents."""
    groups = {}
    for name, meta in inv['files'].items():
        if meta['category'] == 'config':
            matches = [p for p in CONFIGS if name == p or name.startswith(p + '/')]
            group = max(matches, key=len) if matches else str(PurePosixPath(name).parent)
            if 'ulauncher' in group: group = 'Ulauncher'
        elif meta['category'] == 'ssh': group = 'SSH'
        elif meta['category'] == 'gpg-pass': group = 'pass'
        else: group = meta['category']
        groups.setdefault(group, []).append(name)
    return groups


def load_selection(home):
    path = inside(Path(home).resolve(), destination_name(Path(home).resolve(), '.config/mighty/personal-selection.json'))
    if not path.is_file(): return None
    data = json.loads(path.read_text())
    if data.get('version') != 1: raise ValueError('Unsupported saved selection')
    selection(data['categories'])
    for name in data.get('paths', []): safe_relative(name)
    return data


def save_selection(home, categories, paths, extra=(), conda_envs=None, pin_folders=()):
    path = inside(Path(home).resolve(), destination_name(Path(home).resolve(), '.config/mighty/personal-selection.json'))
    data = {'version': 1, 'categories': sorted(selection(categories)),
            'paths': [str(safe_relative(name)) for name in paths],
            'extra': list(extra), 'conda_envs': conda_envs,
            'pin_folders': [str(safe_relative(name)) for name in pin_folders]}
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, pending = tempfile.mkstemp(prefix='.selection-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream: json.dump(data, stream, ensure_ascii=False, indent=2)
        os.replace(pending, path)
    finally: Path(pending).unlink(missing_ok=True)
    return data


def conda_environments(home, packages=True):
    home = Path(home).resolve()
    exe = conda_command(home)
    if not exe: raise ValueError('Conda is not installed')
    prefixes = json.loads(run([exe, 'env', 'list', '--json']))['envs']
    result = []
    for prefix in prefixes:
        entry = {'name': Path(prefix).name, 'prefix': prefix,
                 'available': (Path(prefix) / 'conda-meta').is_dir()}
        if packages and entry['available']:
            rows = json.loads(run([exe, 'list', '--prefix', prefix, '--json']))
            entry['packages'] = [{k: row.get(k, '') for k in ('name','version','build_string')} for row in rows]
        result.append(entry)
    return result


class CommandError(RuntimeError):
    """A subprocess failed without exposing its private stderr."""


def run(args, **kwargs):
    checkpoint()
    input_data = kwargs.pop('input', None)
    with subprocess.Popen(args, stdin=subprocess.PIPE if input_data is not None else None,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs) as process:
        try:
            while True:
                try:
                    output, _ = process.communicate(input=input_data, timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    input_data = None
                    checkpoint()
        except BaseException:
            process.kill()
            process.communicate()
            raise
    if process.returncode:
        # GPG/Conda errors can contain private paths or tokens. Keep console errors generic.
        raise CommandError(Path(args[0]).name + ' failed; no complete export/restoration was reported')
    return output


def gpg(home, *args):
    return ['gpg', '--homedir', str(user_location(home, 'GNUPGHOME', '.gnupg')), *args]


def conda_command(home):
    for p in (home / '.miniforge3/bin/conda', home / 'miniforge3/bin/conda',
              home / '.miniconda3/bin/conda', home / 'miniconda3/bin/conda'):
        if p.is_file(): return str(p)
    return shutil.which('conda')


def conda_portability(recipe):
    """Describe machine-local dependencies without exposing channels or tokens."""
    import re
    encoded = json.dumps(recipe)
    issues = []
    if re.search(r'file:|(?:^|[ \"=])(?:/(?:home|mnt|media|opt|tmp)/|\.\.?/|~/|-e |--editable )', encoded):
        issues.append('Local paths require review and remapping before environment creation')
    if any(isinstance(item, dict) and item.get('pip') for item in recipe.get('dependencies', [])):
        issues.append('pip packages need their own available sources and compatible builds')
    return issues


def pinned_folders(home, folders):
    result = []
    for name in dict.fromkeys(folders):
        checkpoint('inventory')
        path = inside(home, name)
        if not path.is_dir():
            raise ValueError('Choose an existing folder inside your home for Files pins')
        details = run(['gio', 'info', '-a', 'metadata::mighty-pinned', str(path)]).decode()
        if any(line.strip() == 'metadata::mighty-pinned: true' for line in details.splitlines()):
            result.append(name)
    return result


def export_metadata(home, categories, dest, conda_envs=None, pin_folders=()):
    generated = {}
    if pin_folders:
        if 'config' not in categories:
            raise ValueError('Files pins require the app settings category')
        generated['files/pins.json'] = json.dumps(pinned_folders(home, pin_folders)).encode()
    key_home = user_location(home, 'GNUPGHOME', '.gnupg') if 'gpg-pass' in categories else None
    if key_home is not None and key_home.is_dir():
        keys = run(gpg(home, '--with-colons', '--list-secret-keys')).decode()
        if any(line.split(':')[0] in ('sec', 'ssb') and len(line.split(':')) > 14 and line.split(':')[14] in ('#', '>') for line in keys.splitlines()):
            raise ValueError('Unavailable/hardware GPG key material cannot be exported as a complete software backup')
        if not any(line.startswith('sec:') for line in keys.splitlines()):
            raise ValueError('No exportable secret GPG keys; handle hardware keys separately')
        # GnuPG's existing pinentry asks for key passphrases. Never collect them in logs.
        for name, opts in [('public.asc', ['--armor', '--export']),
                           ('secret.asc', ['--armor', '--export-secret-keys']),
                           ('ownertrust.txt', ['--export-ownertrust'])]:
            data = run(gpg(home, *opts))
            if name == 'secret.asc' and not data: raise ValueError('Empty secret-key export')
            generated['gpg/' + name] = data
        for name in ('gpg.conf', 'gpg-agent.conf', 'dirmngr.conf'):
            path = key_home / name
            if path.is_file() and not path.is_symlink():
                generated['gpg/' + name] = path.read_bytes()
        revocations = key_home / 'openpgp-revocs.d'
        if revocations.is_dir():
            for p in revocations.iterdir():
                if p.is_file() and not p.is_symlink(): generated['gpg/revocations/' + p.name] = p.read_bytes()
    elif 'gpg-pass' in categories and user_location(home, 'PASSWORD_STORE_DIR', '.password-store').exists():
        raise ValueError('Password store exists but GPG home is missing; backup would be incomplete')
    if 'conda' in categories:
        exe = conda_command(home)
        if not exe: raise ValueError('Conda was selected but no executable was found')
        envs = json.loads(run([exe, 'env', 'list', '--json']))['envs']
        if conda_envs is not None:
            if not set(conda_envs) <= set(envs): raise ValueError('Unknown Conda environment selected')
            envs = [prefix for prefix in envs if prefix in set(conda_envs)]
        for index, prefix in enumerate(envs):
            checkpoint("conda")
            # Conda may record environments removed since the last session.
            if not (Path(prefix) / 'conda-meta').is_dir():
                raise ValueError('A listed Conda environment is missing; review inventory')
            base = f'conda/env-{index:03d}'
            import yaml
            for filename, flags in [('environment.yml', []), ('portable.yml', ['--from-history'])]:
                recipe = yaml.safe_load(run([exe, 'env', 'export', '--prefix', prefix, *flags]))
                if not isinstance(recipe, dict) or not isinstance(recipe.get('dependencies'), list):
                    raise ValueError('Conda returned an invalid environment recipe')
                recipe.pop('prefix', None)  # Never recreate into an obsolete absolute source prefix.
                generated[base + '/' + filename] = yaml.safe_dump(recipe, sort_keys=False).encode()
            warnings = conda_portability(yaml.safe_load(generated[base + '/environment.yml']))
            generated[base + '/portability.json'] = json.dumps(warnings).encode()
            # --explicit alone does not include pip packages; full YAML above does.
            generated[base + '/explicit.txt'] = run([exe, 'list', '--prefix', prefix, '--explicit'])
            pip = run([exe, 'list', '--prefix', prefix, '--json'])
            generated[base + '/packages.json'] = pip
            generated[base + '/origin.json'] = json.dumps({'name': Path(prefix).name, 'prefix': prefix}).encode()
    if 'gnome' in categories:
        if home != Path.home().resolve():
            raise ValueError('GNOME settings belong to the active session; export them from that user account')
        if not shutil.which('dconf'): raise ValueError('dconf is required to export GNOME settings')
        desktop = desktop_name()
        generated['gnome/desktop.txt'] = desktop.encode()
        for index, path in enumerate(desktop_roots(desktop)):
            generated[f'gnome/{index}.ini'] = run(['dconf', 'dump', path])
    for name, data in generated.items():
        p = dest / name; p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        p.write_bytes(data); p.chmod(0o600)
    return generated


def crypt(source, output, password, decrypt=False):
    if not password or '\n' in password or len(password.encode()) > 3000:
        raise ValueError('Enter a nonempty single-line backup password')
    # Use a private GnuPG home: symmetric backup does not depend on the keys backed up.
    with tempfile.TemporaryDirectory(prefix='mighty-crypt-') as tmp:
        os.chmod(tmp, 0o700)
        readfd, writefd = os.pipe()
        try:
            os.write(writefd, password.encode() + b'\n'); os.close(writefd); writefd = None
            args = ['gpg', '--homedir', tmp, '--batch', '--no-tty', '--pinentry-mode', 'loopback',
                    '--no-symkey-cache', '--passphrase-fd', str(readfd), '--output', str(output)]
            args += ['--decrypt'] if decrypt else ['--symmetric', '--cipher-algo', 'AES256']
            run([*args, '--', str(source)], pass_fds=(readfd,))
        finally:
            os.close(readfd)
            if writefd is not None: os.close(writefd)


@locked_home
def export_backup(home, output, password, categories=CATEGORIES, extra=(), paths=None, conda_envs=None, pin_folders=()):
    home, output = Path(home).resolve(), Path(output).absolute()
    categories = selection(categories)
    checkpoint('inventory')
    if output.exists() or output.is_symlink(): raise FileExistsError('Destination exists')
    if output.parent.is_symlink(): raise ValueError('Linked destination refused')
    # Stage under a private 0700 directory, never in a public/shared tree.
    with tempfile.TemporaryDirectory(prefix='mighty-export-') as tmp:
        tmp = Path(tmp); tmp.chmod(0o700)
        inv = inventory(home, categories, extra, paths)
        if shutil.disk_usage(tmp).free < inv['bytes'] * 2 + 4 * 1024 * 1024:
            raise OSError('Not enough temporary disk space for this backup')
        generated = export_metadata(home, categories, tmp / 'generated', conda_envs, pin_folders)
        manifest = {'format': 'mighty-personal', 'version': 1, 'categories': sorted(categories),
                    'files': inv['files'], 'generated': {}, 'skipped': inv['skipped'],
                    'source_home': str(home)}
        with tarfile.open(tmp / 'payload.tar', 'w') as archive:
            for name, meta in inv['files'].items():
                checkpoint('archive')
                data = inside(home, meta.get('source', name)).read_bytes()
                meta['sha256'] = hashlib.sha256(data).hexdigest()
                meta['bytes'] = len(data)
                info = tarfile.TarInfo('home/' + name);info.size = len(data);info.mode = meta['mode'] & 0o777
                import io
                archive.addfile(info, io.BytesIO(data))
            for name, data in generated.items():
                meta = {'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data)}
                manifest['generated'][name] = meta
                archive.add(tmp / 'generated' / name, arcname='generated/' + name, recursive=False)
            data = json.dumps(manifest, ensure_ascii=False, indent=2).encode()
            info = tarfile.TarInfo('manifest.json');info.size = len(data);info.mode = 0o600
            import io
            archive.addfile(info, io.BytesIO(data))
        if shutil.disk_usage(output.parent).free < (tmp / 'payload.tar').stat().st_size + 1024 * 1024:
            raise OSError('Not enough space at the backup destination')
        # Encrypt beside destination, then publish without replacing any existing file.
        fd, pending = tempfile.mkstemp(prefix='.mighty-encrypted-', dir=output.parent)
        os.close(fd);os.unlink(pending)
        try:
            checkpoint('encrypt')
            crypt(tmp / 'payload.tar', pending, password)
            try:
                os.chmod(pending, 0o600)
            except OSError as error:
                if error.errno not in (errno.EPERM, errno.EOPNOTSUPP):
                    raise
            checkpoint('publish')
            publish(pending, output)
        finally:
            Path(pending).unlink(missing_ok=True)
    return {'files': len(inv['files']), 'generated': len(generated), 'skipped': inv['skipped'],
            'bytes': output.stat().st_size, 'output': str(output),
            'private_permissions': not bool(output.stat().st_mode & 0o077),
            'warnings': [] if not output.stat().st_mode & 0o077 else
                        ['The destination does not enforce private Unix permissions; the backup remains encrypted']}


class BackupReadError(OSError):
    """The selected encrypted file could not be read."""


class BackupDecryptError(RuntimeError):
    """GnuPG could not decrypt the selected backup."""


def open_backup(source, password, work):
    checkpoint('decrypt')
    if not source:
        raise BackupReadError('Choose an encrypted backup file')
    source = Path(source)
    try:
        if not source.is_file():
            raise OSError('Expected a regular backup file')
        with source.open('rb') as encrypted:
            encrypted.read(1)
    except OSError as error:
        raise BackupReadError('Could not read the encrypted backup file') from error
    payload = work / 'payload.tar'
    try:
        crypt(source, payload, password, decrypt=True)
    except CommandError as error:
        raise BackupDecryptError('GnuPG could not decrypt the backup') from error
    # No extractall: reject duplicate names, traversal, links, devices and unknown payloads.
    with tarfile.open(payload) as archive:
        members = archive.getmembers()
        names = [m.name for m in members]
        if len(names) != len(set(names)): raise ValueError('Duplicate backup members')
        for member in members:
            safe_relative(member.name)
            if not member.isfile() or member.size > 2 * 1024**3:
                raise ValueError('Only regular files up to 2 GiB are supported')
        if sum(m.size for m in members) > 16*1024**3:
            raise ValueError('Backup exceeds the 16 GiB personal-settings limit')
        manifest = json.load(archive.extractfile('manifest.json'))
        if manifest.get('format') != 'mighty-personal' or manifest.get('version') != 1:
            raise ValueError('Unsupported backup format')
        selection(manifest.get('categories', []))
        source_home = manifest.get('source_home')
        if source_home is not None and (not isinstance(source_home, str) or not Path(source_home).is_absolute() or '\0' in source_home):
            raise ValueError('Invalid source home in backup metadata')
        for name, meta in manifest['files'].items():
            safe_relative(name)
            if meta.get('category') not in CATEGORIES or not isinstance(meta.get('mode'),int):
                raise ValueError('Invalid backup file metadata')
        expected = {'manifest.json'} | {'home/' + n for n in manifest['files']} | {'generated/' + n for n in manifest['generated']}
        if set(names) != expected: raise ValueError('Archive and manifest differ')
        for kind in ('files', 'generated'):
            for name, meta in manifest[kind].items():
                checkpoint('verify')
                safe_relative(name)
                data = archive.extractfile(('home/' if kind == 'files' else 'generated/') + name).read()
                if hashlib.sha256(data).hexdigest() != meta['sha256']:
                    raise ValueError('Backup content failed integrity verification')
                path = work / ('home' if kind == 'files' else 'generated') / name
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                path.write_bytes(data);path.chmod(0o600)
    return manifest



def trial_backup(source, password):
    """Recover the whole archive privately, validate recipes, then remove plaintext.

    Never import GPG keys, load dconf, execute recipes or inspect the user's home.
    Integrity does not prove key usability or future package availability.
    """
    with tempfile.TemporaryDirectory(prefix='mighty-backup-trial-') as temporary:
        work = Path(temporary);work.chmod(0o700)
        manifest = open_backup(source, password, work)
        recovered = [work/'home'/name for name in manifest['files']]
        metadata = [work/'generated'/name for name in manifest['generated']]
        for path in recovered + metadata:
            if not path.is_file() or stat.S_IMODE(path.stat().st_mode) != 0o600:
                raise ValueError('Temporary recovery is not a private regular file')
        recipes = {}
        for name in manifest['generated']:
            if name.startswith('conda/'):
                parts = PurePosixPath(name).parts
                if len(parts) != 3: raise ValueError('Invalid Conda recipe layout')
                recipes.setdefault(parts[1], set()).add(parts[2])
        required = {'environment.yml','portable.yml','explicit.txt','packages.json','origin.json'}
        for folder, names in recipes.items():
            if not required <= names or names - required - {'portability.json'}:
                raise ValueError('Incomplete Conda recovery recipes')
            if 'portability.json' in names:
                warnings = json.loads((work / 'generated/conda' / folder / 'portability.json').read_text())
                if not isinstance(warnings, list) or not all(isinstance(item, str) for item in warnings):
                    raise ValueError('Invalid Conda portability report')
            base = work/'generated/conda'/folder
            import yaml
            def read_metadata(filename, yaml_format=False):
                try:
                    text=(base/filename).read_text()
                    return yaml.safe_load(text) if yaml_format else json.loads(text)
                except (UnicodeError, ValueError, yaml.YAMLError):
                    raise ValueError('Invalid Conda recovery metadata (contents hidden)') from None
            for filename in ('environment.yml','portable.yml'):
                data = read_metadata(filename, yaml_format=True)
                if not isinstance(data,dict) or not isinstance(data.get('dependencies'),list) or 'prefix' in data:
                    raise ValueError('Invalid Conda recovery YAML')
                for item in data['dependencies']:
                    if isinstance(item,str) and item.strip(): continue
                    if isinstance(item,dict) and set(item)=={'pip'} and isinstance(item['pip'],list) and all(isinstance(v,str) and v.strip() for v in item['pip']): continue
                    raise ValueError('Invalid Conda dependency declaration')
            if not isinstance(read_metadata('packages.json'),list):
                raise ValueError('Invalid Conda package list')
            origin = read_metadata('origin.json')
            if not isinstance(origin,dict) or not all(isinstance(origin.get(key),str) for key in ('name','prefix')):
                raise ValueError('Invalid Conda environment metadata')
            try: lines=(base/'explicit.txt').read_text().splitlines()
            except UnicodeError: raise ValueError('Invalid Conda explicit specification (contents hidden)') from None
            if '@EXPLICIT' not in lines: raise ValueError('Invalid Conda explicit specification')
        report = {'ok': True, 'integrity': 'verified', 'files_recovered': len(recovered),
                  'metadata_recovered': len(metadata), 'bytes_recovered': sum(p.stat().st_size for p in recovered+metadata),
                  'conda_recipe_sets_validated': len(recipes), 'personal_settings_changed': False,
                  'gpg_keys_imported': False, 'environments_created': False,
                  'gnome_settings_applied': False, 'contents_displayed': False,
                  'limits': ['Key usability and package availability are not tested',
                             'Plaintext cleanup is not forensic secure erasure']}
    # Return only after TemporaryDirectory cleanup has completed successfully.
    report['temporary_files_removed'] = True
    return report


def compatible_app_settings(root, data, cross_desktop=False):
    """Filter the newly supported app schemas against the destination's installed keys."""
    if not cross_desktop and root not in ('/org/gnome/TextEditor/', '/org/gnome/nautilus/'):
        return data, 0
    import configparser
    from gi.repository import Gio, GLib
    import io
    settings = configparser.ConfigParser(interpolation=None)
    settings.optionxform = str
    settings.read_string(data.decode())
    if settings.defaults():
        raise ValueError('Unexpected defaults in app settings')
    if cross_desktop:
        old, new = ('wm/keybindings', 'keybindings/wm')
        if root == GNOME[0]:
            old, new = new, old
        if old in settings and new not in settings:
            settings[new] = dict(settings[old])
            settings.remove_section(old)
    source = Gio.SettingsSchemaSource.get_default()
    omitted = 0
    for section in list(settings.sections()):
        identifier = 'org.gnome.TextEditor' if root.endswith('TextEditor/') and section == '/' else 'org.gnome.nautilus.' + section
        if cross_desktop:
            identifier = (root.strip('/') + '/' + section).replace('/', '.')
        schema = source.lookup(identifier, True) if source else None
        expected_path = root if section == '/' else root + section.strip('/') + '/'
        if schema is None or schema.get_path() != expected_path:
            omitted += len(settings[section])
            settings.remove_section(section)
            continue
        for key, value in list(settings[section].items()):
            try:
                if cross_desktop and key not in PORTABLE_KEYS.get('wm/keybindings' if section == 'keybindings/wm' else section, set()):
                    raise ValueError('Desktop-specific key')
                if not schema.has_key(key):
                    raise ValueError('Unavailable key')
                definition = schema.get_key(key)
                variant = GLib.Variant.parse(definition.get_value_type(), value, None, None)
                if not definition.range_check(variant):
                    raise ValueError('Out-of-range setting')
            except (ValueError, GLib.Error):
                settings.remove_option(section, key)
                omitted += 1
    output = io.StringIO()
    settings.write(output)
    return output.getvalue().encode(), omitted


def restored_file_data(home, name, data, manifest):
    destination = inside(home, destination_name(home, name))
    if name == '.hidden' and destination.is_file():
        lines = dict.fromkeys((destination.read_text() + '\n' + data.decode()).splitlines())
        return ('\n'.join(line for line in lines if line) + '\n').encode()
    if name in ('.config/gtk-3.0/bookmarks', '.config/gtk-4.0/bookmarks'):
        from urllib.parse import unquote, urlsplit
        source = Path(manifest.get('source_home', str(home)))
        lines = []
        for line in data.decode().splitlines():
            uri, separator, label = line.partition(' ')
            parsed = urlsplit(uri)
            path = Path(unquote(parsed.path))
            if parsed.scheme == 'file' and parsed.netloc in ('', 'localhost') and source.is_absolute() and path.is_relative_to(source):
                uri = (home / path.relative_to(source)).as_uri()
            lines.append(uri + separator + label)
        # Existing labels win for bookmarks already present on the destination.
        previous = destination.read_text().splitlines() if destination.is_file() else []
        bookmarks = {}
        for line in previous + lines:
            if line.strip():
                bookmarks.setdefault(line.partition(' ')[0], line)
        return ('\n'.join(bookmarks.values()) + '\n').encode()
    return data


def restore_plan(manifest, home, categories, work=None):
    home = Path(home).resolve();categories = selection(categories)
    plan = []
    for name, meta in manifest['files'].items():
        if meta['category'] not in categories: continue
        dest = inside(home, destination_name(home, name))
        mode = 0o600 if meta['category'] in ('ssh','gpg-pass') else meta['mode'] & 0o777
        item = {'path': name, 'category': meta['category'], 'backup_bytes': meta['bytes'],
                'sensitive': meta['category'] in ('ssh','gpg-pass'), 'content_displayed': False}
        if not dest.exists(): item.update(action='create', state='new')
        elif not dest.is_file(): item.update(action='conflict', state='not-a-file')
        else:
            wanted_hash = meta['sha256']
            if work is not None:
                wanted = restored_file_data(home, name, (work / 'home' / name).read_bytes(), manifest)
                wanted_hash = hashlib.sha256(wanted).hexdigest()
            local_hash = hashlib.sha256(dest.read_bytes()).hexdigest()
            same_hash = local_hash == wanted_hash
            same_mode = stat.S_IMODE(dest.stat().st_mode) == mode
            item.update(action='skip' if same_hash and same_mode else 'conflict',
                        state='identical' if same_hash and same_mode else 'different',
                        local_bytes=dest.stat().st_size, same_content=same_hash, same_permissions=same_mode,
                        local_sha256=local_hash, local_mode=stat.S_IMODE(dest.stat().st_mode))
        if name in ('.hidden', '.config/gtk-3.0/bookmarks', '.config/gtk-4.0/bookmarks'):
            item['merge_lines'] = True
        plan.append(item)
    for name in manifest['generated']:
        category = {'gpg': 'gpg-pass', 'conda': 'conda', 'gnome': 'gnome', 'files': 'config'}.get(name.split('/')[0])
        if category in categories:
            action = 'import' if category in ('gpg-pass', 'gnome') else 'folder-pins' if name.startswith('files/') else 'recipe'
            if category == 'gnome' and work is not None:
                source = source_desktop(work / 'generated/gnome')
                if source != desktop_name():
                    action = 'compatible-settings' if name == 'gnome/0.ini' else 'archive-only'
            if category == 'gpg-pass' and user_location(home, 'GNUPGHOME', '.gnupg').exists(): action = 'conflict-merge-existing-gpg'
            plan.append({'path':'generated/'+name, 'action':action, 'state':action,
                         'category':category, 'sensitive':category=='gpg-pass','content_displayed':False})
    return plan


@locked_home
def restore_backup(source, home, password, categories=CATEGORIES, apply=False,
                   overwrite=False, apply_gnome=False, paths=None, decisions=None, expected_review=None, apply_pins=False):
    home = Path(home).resolve();categories = selection(categories)
    if not home.is_dir(): raise ValueError('Restoration home must exist')
    if apply_gnome and home != Path.home().resolve():
        raise ValueError('Apply GNOME settings only from the destination user session')
    with tempfile.TemporaryDirectory(prefix='mighty-restore-') as tmp:
        tmp = Path(tmp);tmp.chmod(0o700)
        manifest = open_backup(source, password, tmp)
        if paths is not None:
            wanted = set(paths)
            for name in wanted: safe_relative(name)
            if not wanted <= set(manifest['files']): raise ValueError('Unknown restoration file')
            manifest['files'] = {name:meta for name,meta in manifest['files'].items() if name in wanted}
        plan = restore_plan(manifest, home, categories, tmp)
        digest=hashlib.sha256(json.dumps(manifest,sort_keys=True).encode())
        for item in plan:
            digest.update(json.dumps(item,sort_keys=True).encode())
            if not item['path'].startswith('generated/'):
                target=inside(home,destination_name(home,item['path']))
                if target.is_file():digest.update(hashlib.sha256(target.read_bytes()).digest())
        review_token=digest.hexdigest()
        if expected_review is not None and expected_review!=review_token:
            raise ValueError('Backup or destination changed since review; review again')
        decisions = decisions or {}
        home_plan = {item['path']:item for item in plan if not item['path'].startswith('generated/')}
        if set(decisions) - set(home_plan) or any(v not in ('keep','replace') for v in decisions.values()):
            raise ValueError('Unknown path or invalid conflict decision')
        for name, item in home_plan.items():
            if decisions.get(name) == 'keep': item['action'] = 'skip'
            elif item['action'] == 'conflict' and (decisions.get(name) == 'replace' or overwrite): item['action'] = 'replace'
        if not apply: return {'plan': plan, 'applied': False, 'review_token':review_token}
        if any(item['action'] == 'conflict' for item in plan):
            raise FileExistsError('Existing files found. Review the plan; overwrite requires an explicit option')
        key_home = user_location(home, 'GNUPGHOME', '.gnupg') if 'gpg-pass' in categories else None
        # Avoid touching existing GPG keyrings by default. This import merges identities.
        if 'gpg-pass' in categories and any(n.startswith('gpg/') for n in manifest['generated']):
            if key_home.exists() and not overwrite:
                raise FileExistsError('Existing GPG home: explicit merge/overwrite permission required')
        pins = []
        if 'config' in categories and 'files/pins.json' in manifest['generated']:
            pins = json.loads((tmp / 'generated/files/pins.json').read_text())
            if not isinstance(pins, list) or not all(isinstance(name, str) for name in pins):
                raise ValueError('Invalid Files pin metadata')
            for name in pins:
                inside(home, name)
        operation_id = uuid.uuid4().hex
        recipes = inside(home, destination_name(home, '.local/share/mighty/restored-environments')) if 'conda' in categories and any(name.startswith('conda/') for name in manifest['generated']) else None
        if recipes is not None and recipes.exists():
            recipes = inside(home, destination_name(home, '.local/share/mighty/restored-environments/restore-' + operation_id))
        # Preflight every destination before any mutation.
        for item in plan:
            if item['path'].startswith('generated/') or item['action']=='skip': continue
            dest = inside(home, destination_name(home, item['path']))
            if dest.exists() and not dest.is_file(): raise ValueError('Destination is not a regular file')
            if item['path'] == '.mighty-personal-recovery' or item['path'].startswith('.mighty-personal-recovery/'):
                raise ValueError('A backup cannot overwrite restoration records')
        if 'gpg-pass' in categories and key_home.is_symlink(): raise ValueError('Linked GPG home refused')
        if 'gpg-pass' in categories and key_home.is_dir():
            if any(p.is_symlink() for p in key_home.rglob('*')):
                raise ValueError('Existing GPG directory contains links; review manually before merging')
        gnome_target = None
        if 'gnome' in categories and any(n.startswith('gnome/') for n in manifest['generated']):
            gnome_target = inside(home, destination_name(home, '.local/share/mighty/restored-gnome'))
            if gnome_target.exists():
                gnome_target = inside(home, destination_name(home, '.local/share/mighty/restored-gnome/restore-' + operation_id))
        if recipes is not None and (recipes.is_symlink() or any(p.is_symlink() for p in recipes.parents)):
            raise ValueError('Linked recipe destination refused')
        checkpoint('restore-files')
        recovery = inside(home, '.mighty-personal-recovery/' + operation_id)
        recovery.mkdir(parents=True, mode=0o700)
        recovery.parent.chmod(0o700)
        record_path = recovery / 'record.json'
        record = {'version': 1, 'status': 'running', 'files': [], 'external': [],
                  'created_directories': [], 'operation': operation_id}
        write_record(record_path, record)
        saved = []
        try:
            for name, meta in manifest['files'].items():
                if meta['category'] not in categories or home_plan[name]['action'] == 'skip':
                    continue
                checkpoint('restore-files')
                dest = inside(home, destination_name(home, name))
                missing = [str(parent.relative_to(home)) for parent in dest.parents
                           if parent != home and not parent.exists()]
                dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                record['created_directories'].extend(reversed(missing))
                data = restored_file_data(home, name, (tmp / 'home' / name).read_bytes(), manifest)
                old_data = dest.read_bytes() if dest.exists() else None
                reviewed = home_plan[name]
                local_hash = hashlib.sha256(old_data).hexdigest() if old_data is not None else None
                if local_hash != reviewed.get('local_sha256') or (old_data is not None and stat.S_IMODE(dest.stat().st_mode) != reviewed.get('local_mode')):
                    raise ValueError('Destination changed during restoration; review again')
                entry = {'path': dest.relative_to(home).as_posix(), 'existed': old_data is not None,
                         'after_sha256': hashlib.sha256(data).hexdigest(),
                         'mode': stat.S_IMODE(dest.stat().st_mode) if old_data is not None else None}
                if old_data is not None:
                    previous = recovery / 'previous' / dest.relative_to(home)
                    previous.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    atomic_write(previous, old_data)
                    entry['before_sha256'] = hashlib.sha256(old_data).hexdigest()
                    old = dest.with_name(dest.name + '.before-mighty-restore')
                    if not old.exists() and not old.is_symlink():
                        # Preserve the original documented recovery path for existing callers.
                        with old.open('xb') as stream:
                            os.chmod(old, 0o600)
                            stream.write(old_data)
                            stream.flush()
                            os.fsync(stream.fileno())
                        saved.append(str(old.relative_to(home)))
                record['files'].append(entry)
                write_record(record_path, record)
                inside(home, dest.relative_to(home).as_posix())
                current_hash = hashlib.sha256(dest.read_bytes()).hexdigest() if dest.is_file() else None
                if current_hash != local_hash:
                    raise ValueError('Destination changed while saving its recovery copy; review again')
                atomic_write(dest, data, 0o600 if meta['category'] in ('ssh', 'gpg-pass') else meta['mode'] & 0o777)
            generated = tmp / 'generated'
            if 'gpg-pass' in categories and (generated / 'gpg/secret.asc').is_file():
                checkpoint('gpg')
                record['external'].append('gpg-import-started')
                write_record(record_path, record)
                key_home.mkdir(mode=0o700, exist_ok=True)
                key_home.chmod(0o700)
                for name in ('public.asc', 'secret.asc'):
                    run(gpg(home, '--batch', '--import', str(generated / 'gpg' / name)))
                run(gpg(home, '--import-ownertrust'), input=(generated / 'gpg/ownertrust.txt').read_bytes())
                for path in (generated / 'gpg').rglob('*'):
                    if path.is_file() and path.name not in ('public.asc', 'secret.asc', 'ownertrust.txt'):
                        rel = path.relative_to(generated / 'gpg')
                        rel = Path('openpgp-revocs.d') / rel.name if rel.parts[0] == 'revocations' else rel
                        dest = inside(home, (key_home / rel).relative_to(home).as_posix())
                        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                        if not dest.exists(): shutil.copy2(path, dest)
            if 'conda' in categories and (generated / 'conda').is_dir():
                checkpoint('conda')
                record['recipes'] = str(recipes.relative_to(home))
                write_record(record_path, record)
                recipes.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                shutil.copytree(generated / 'conda', recipes)
            if 'gnome' in categories and (generated / 'gnome').is_dir():
                checkpoint('gnome')
                record['gnome_dump'] = str(gnome_target.relative_to(home))
                write_record(record_path, record)
                gnome_target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                shutil.copytree(generated / 'gnome', gnome_target)
            skipped_pins = []
            if apply_pins and pins:
                checkpoint('files-pins')
                record['external'].append('files-pins-started')
                write_record(record_path, record)
                for name in pins:
                    target = inside(home, name)
                    if not target.is_dir():
                        skipped_pins.append(name)
                        continue
                    run(['gio', 'set', '-t', 'string', str(target), 'metadata::mighty-pinned', 'true'])
            omitted_gnome_settings = 0
            if 'gnome' in categories and apply_gnome:
                checkpoint('gnome')
                record['external'].append('gnome-settings-started')
                write_record(record_path, record)
                source = source_desktop(generated / 'gnome')
                destination = desktop_name()
                cross_desktop = source != destination
                roots = desktop_roots(destination)
                if cross_desktop:
                    roots = roots[:1]
                for index, path in enumerate(roots):
                    file = generated / f'gnome/{index}.ini'
                    if file.is_file():
                        before = recovery / 'gnome-before' / f'{index}.ini'
                        before.parent.mkdir(mode=0o700, exist_ok=True)
                        atomic_write(before, run(['dconf', 'dump', path]))
                        compatible, omitted = compatible_app_settings(path, file.read_bytes(), cross_desktop)
                        omitted_gnome_settings += omitted
                        if compatible.strip():
                            run(['dconf', 'load', path], input=compatible)
            # Normal per-user font cache update, only when restoring to the active home.
            if 'fonts' in categories and home == Path.home().resolve() and shutil.which('fc-cache'):
                run(['fc-cache', '-f'])
            record['status'] = 'complete'
            write_record(record_path, record)
        except BaseException as error:
            record['status'] = 'interrupted'
            try:
                write_record(record_path, record)
            except OSError:
                pass  # The last durable record still describes every attempted file replacement.
            raise RuntimeError('Restoration stopped. Review recovery record: ' + str(record_path)) from error
        return {'plan': plan, 'applied': True, 'saved_previous_files': saved,
                'recovery_record': str(record_path),
                'recipes': str(recipes) if recipes is not None else None,
                'gnome_dump': str(gnome_target) if gnome_target is not None else None,
                'skipped': skipped_pins + ([f'{omitted_gnome_settings} incompatible app settings omitted'] if omitted_gnome_settings else []), 'pins_applied': bool(apply_pins and pins),
                'conda_warnings': {path.parent.name: json.loads(path.read_text())
                                   for path in (generated / 'conda').glob('*/portability.json')},
                'gnome_applied': bool('gnome' in categories and apply_gnome)}


@locked_home
def undo_restore(home, record_path, apply=False, expected_review=None):
    home = Path(home).resolve()
    path = Path(record_path).absolute()
    root = inside(home, '.mighty-personal-recovery')
    if not path.is_relative_to(root) or path.name != 'record.json':
        raise ValueError('Choose a Personal Environment recovery record')
    inside(home, path.relative_to(home).as_posix())
    record = json.loads(path.read_text())
    if record.get('version') != 1:
        raise ValueError('Unsupported recovery record')
    plan = []
    for entry in reversed(record['files']):
        destination = inside(home, entry['path'])
        if destination.exists() and not destination.is_file():
            raise ValueError('Recovery destination is not a regular file')
        previous = path.parent / 'previous' / entry['path']
        if entry['existed']:
            inside(home, previous.relative_to(home).as_posix())
            if hashlib.sha256(previous.read_bytes()).hexdigest() != entry['before_sha256']:
                raise ValueError('Recovery copy failed integrity verification')
        digest = hashlib.sha256(destination.read_bytes()).hexdigest() if destination.is_file() else None
        if digest == entry.get('before_sha256') or (digest is None and not entry['existed']):
            continue
        if digest != entry['after_sha256']:
            raise ValueError('A restored file changed afterwards; preserve it before undoing: ' + entry['path'])
        plan.append(entry)
    review_token = hashlib.sha256(json.dumps({'record': record, 'plan': plan}, sort_keys=True).encode()).hexdigest()
    if expected_review is not None and expected_review != review_token:
        raise ValueError('Recovery record or files changed since review; review again')
    if apply:
        for entry in plan:
            checkpoint('undo')
            destination = inside(home, entry['path'])
            if not destination.is_file() or hashlib.sha256(destination.read_bytes()).hexdigest() != entry['after_sha256']:
                raise ValueError('A file changed during recovery; review again')
            if entry['existed']:
                atomic_write(destination, (path.parent / 'previous' / entry['path']).read_bytes(), entry['mode'] & 0o777)
            else:
                destination.unlink()
                sync_directory(destination.parent)
        for name in sorted(set(record.get('created_directories', [])), key=lambda value: value.count('/'), reverse=True):
            directory = inside(home, name)
            try:
                directory.rmdir()
            except OSError:
                pass
        record['status'] = 'files-undone'
        write_record(path, record)
    return {'applied': apply, 'files': len(plan), 'review_token': review_token, 'external_steps': record.get('external', []),
            'recovery_record': str(path)}


@locked_home
def create_conda(home, recipe, name, allow_local_paths=False):
    home, recipe = Path(home).resolve(), Path(recipe).resolve()
    base = inside(home, destination_name(home, '.local/share/mighty/restored-environments'))
    if not recipe.is_relative_to(base) or recipe.name not in ('environment.yml', 'portable.yml'):
        raise ValueError('Choose a restored environment or portable YAML recipe')
    import re
    if name in ('base', 'root'): raise ValueError('Choose a new name, not base or root')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', name): raise ValueError('Invalid new environment name')
    exe = conda_command(home)
    if not exe: raise ValueError('Conda is not installed')
    import yaml
    contents = yaml.safe_load(recipe.read_text())
    if not isinstance(contents, dict) or not isinstance(contents.get('dependencies'), list):
        raise ValueError('Invalid Conda recipe')
    if not allow_local_paths and any('Local paths' in warning for warning in conda_portability(contents)):
        raise ValueError('Review and remap local paths in this restored recipe; then explicitly allow local paths to create the environment')
    existing = json.loads(run([exe, 'env', 'list', '--json']))['envs']
    if any(Path(p).name == name for p in existing): raise FileExistsError('Environment name already exists')
    # conda env create refuses to replace an existing prefix. Network access is explicit here.
    run([exe, 'env', 'create', '--name', name, '--file', str(recipe)])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version='Mighty Personal Environment '+Path(__file__).with_name('VERSION').read_text().strip())
    parser.add_argument('--home', type=Path, default=Path.home())
    parser.add_argument('--categories', default=','.join(CATEGORIES))
    parser.add_argument('--extra-config', action='append', default=[])
    parser.add_argument('--path', action='append', help='Selected file or subtree; repeat to select several')
    parser.add_argument('--conda-env', action='append', help='Conda prefix to export; repeat as needed')
    parser.add_argument('--pin-folder', action='append', default=[], help='Home-relative Files folder to check for a persistent pin; repeat as needed')
    parser.add_argument('--selection-file', type=Path, help='JSON selection (no passwords)')
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('inventory')
    sub.add_parser('conda-list')
    trial = sub.add_parser('trial', help='Recover and validate the whole backup temporarily without applying it')
    trial.add_argument('source', type=Path)
    ex = sub.add_parser('export');ex.add_argument('output', type=Path)
    rs = sub.add_parser('restore');rs.add_argument('source', type=Path)
    rs.add_argument('--apply', action='store_true');rs.add_argument('--overwrite', action='store_true')
    rs.add_argument('--apply-gnome', action='store_true')
    rs.add_argument('--apply-pins', action='store_true', help='Restore saved pins only on folders that already exist')
    rs.add_argument('--decisions', type=Path, help='JSON mapping of each file to keep/replace')
    rs.add_argument('--review-token', help='Require unchanged archive and compared files since the dry-run review')
    undo = sub.add_parser('undo', help='Review or undo file changes from a restoration record')
    undo.add_argument('record', type=Path)
    undo.add_argument('--apply', action='store_true')
    cc = sub.add_parser('conda-create');cc.add_argument('recipe', type=Path);cc.add_argument('--name', required=True)
    cc.add_argument('--allow-local-paths', action='store_true', help='Confirm that machine-local recipe paths have been reviewed/remapped')
    args = parser.parse_args();categories = args.categories.split(',')
    if args.selection_file:
        chosen = json.loads(args.selection_file.read_text())
        categories = chosen['categories'];args.path = chosen.get('paths')
        args.extra_config = chosen.get('extra', []);args.conda_env = chosen.get('conda_envs')
        args.pin_folder = chosen.get('pin_folders', [])
    if args.action == 'inventory': result = inventory(args.home, categories, args.extra_config, args.path)
    elif args.action == 'undo': result = undo_restore(args.home, args.record, args.apply)
    elif args.action == 'conda-list': result = conda_environments(args.home)
    elif args.action == 'conda-create': create_conda(args.home, args.recipe, args.name, args.allow_local_paths);result = {'created': args.name}
    else:
        password = getpass.getpass('Backup password / Contraseña del respaldo: ')
        if args.action == 'trial': result = trial_backup(args.source, password)
        elif args.action == 'export':
            if password != getpass.getpass('Repeat / Repetir: '): parser.error('Passwords differ')
            result = export_backup(args.home, args.output, password, categories, args.extra_config, args.path, args.conda_env, args.pin_folder)
        else: result = restore_backup(args.source, args.home, password, categories,
                                      args.apply, args.overwrite, args.apply_gnome, args.path,
                                      json.loads(args.decisions.read_text()) if args.decisions else None, args.review_token, args.apply_pins)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    try: main()
    except (ValueError, RuntimeError, OSError, KeyError) as error:
        raise SystemExit(str(error))
