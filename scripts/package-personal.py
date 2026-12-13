#!/usr/bin/env python3
"""Build the standalone personal environment utility for Mint and Debian."""
from pathlib import Path
import hashlib
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'app/personal'
VERSION = (SOURCE / 'VERSION').read_text().strip().replace('-dev', '~dev1')


def build():
    output = ROOT / 'output/mighty-personal'
    output.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        app = stage / 'usr/share/mighty-personal'
        app.mkdir(parents=True)
        for name in ('VERSION', 'backup.py', 'gui.py', 'operations.py', 'gtk_editors.py',
                     'backup-guide-es.txt', 'backup-guide-en.txt'):
            shutil.copyfile(SOURCE / name, app / name)
        for icon in (ROOT / 'assets/branding/apps/personal-approved').glob('mighty-personal-*.png'):
            size = icon.stem.split('-')[-1]
            dest = stage / f'usr/share/icons/hicolor/{size}x{size}/apps/mighty-personal.png'
            dest.parent.mkdir(parents=True)
            shutil.copyfile(icon, dest)
        for name, command in [('mighty-personal', 'gui.py backup'), ('mighty-personal-cli', 'backup.py')]:
            launcher = stage / 'usr/bin' / name
            launcher.parent.mkdir(parents=True, exist_ok=True)
            launcher.write_text(f'#!/bin/sh\nexec /usr/bin/python3 /usr/share/mighty-personal/{command} "$@"\n')
            launcher.chmod(0o755)
        desktop = stage / 'usr/share/applications/org.mighty.PersonalEnvironment.desktop'
        desktop.parent.mkdir()
        desktop.write_text("""[Desktop Entry]
Type=Application
Name=Mighty Personal Environment
Name[es]=Entorno personal de Mighty
Exec=/usr/bin/mighty-personal
Icon=mighty-personal
Terminal=false
Categories=Utility;
""")
        docs = stage / 'usr/share/doc/mighty-personal'
        docs.mkdir(parents=True)
        shutil.copyfile(ROOT / 'LICENSE', docs / 'copyright')
        (stage / 'DEBIAN').mkdir()
        (stage / 'DEBIAN/control').write_text(f"""Package: mighty-personal
Version: {VERSION}
Architecture: all
Section: utils
Priority: optional
Maintainer: Mighty <mighty@localhost>
Depends: python3 (>= 3.11), python3-gi, gir1.2-gtk-4.0, gir1.2-adw-1 (>= 1.2), python3-yaml, gnupg, dconf-cli, libglib2.0-bin, fontconfig
Description: Personal backup and selective restore for GNOME and Cinnamon
""")
        target = output / f'mighty-personal_{VERSION}_all.deb'
        subprocess.run(['dpkg-deb', '--root-owner-group', '--build', stage, target], check=True)
        (output / 'SHA256SUMS').write_text(hashlib.sha256(target.read_bytes()).hexdigest() + '  ' + target.name + '\n')


if __name__ == '__main__':
    build()
