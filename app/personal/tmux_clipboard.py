#!/usr/bin/python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Desktop clipboard bridge; paste through a tmux buffer, never shell text."""
import os
import shutil
import subprocess
import sys


def command(action, env=os.environ, which=shutil.which):
    if env.get('WAYLAND_DISPLAY') and which('wl-copy') and which('wl-paste'):
        return ['wl-copy'] if action == 'copy' else ['wl-paste', '--no-newline']
    if env.get('DISPLAY') and which('xclip'):
        return ['xclip', '-selection', 'clipboard'] + (['-o'] if action == 'paste' else [])
    return None


def main():
    action = sys.argv[1] if len(sys.argv) == 2 else ''
    if action not in ('copy', 'paste'):
        raise SystemExit('Usage: mighty-tmux-clipboard copy|paste')
    argv = command(action)
    if argv is None:
        if action == 'copy':
            # Still preserve text in tmux when no local graphical session exists.
            return subprocess.call(['tmux', 'load-buffer', '-'], stdin=sys.stdin.buffer)
        print('No desktop clipboard. Ctrl-b } pastes the internal tmux buffer.', file=sys.stderr)
        return 1
    if action == 'copy':
        data = sys.stdin.buffer.read()
        subprocess.run(['tmux', 'load-buffer', '-'], input=data, check=True)
        return subprocess.run(argv, input=data, check=False).returncode
    data = subprocess.check_output(argv)
    # Never interpret clipboard content as commands or substitute it into a shell.
    subprocess.run(['tmux', 'load-buffer', '-b', 'mighty-desktop', '-'], input=data, check=True)
    return subprocess.call(['tmux', 'paste-buffer', '-p', '-d', '-b', 'mighty-desktop'])


if __name__ == '__main__':
    raise SystemExit(main())
