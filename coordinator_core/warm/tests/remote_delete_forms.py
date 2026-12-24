"""Recursive deletes that ssh runs on another box: one table for the engine, the fallback and the launcher.

Nothing runs the questions and nothing is looked up. The rules:
- The remote command is what follows the options and the host, joined by blanks, and is read as a shell reads it. A
  heredoc, a here-string or an `echo` piped in is read too where the remote side runs its standard input.
- `/d/x`, as Git Bash writes it, is `D:/x`.
- A relative target starts in the other box's home folder; every home folder is `~`; upper and lower case are one.
- Refused: a drive, a mount root, a home folder or what holds them, every folder directly in a home folder except
  scratch, builds, tmp and temp, a repository's `.git`, `~/dev`, `~/X`, `D:/dev`, `D:/X`, and there or in `D:/` a
  folder with the last name of a `repos.*` path; the contents of each like the folder.
- `remote_roots.<host>` and `remote_roots.any`: entries as in `paths.protected_roots`, `~` too. The host is compared
  with the name typed after user@ and with `-o HostName=`, and matches a part of either between `-` and `.`. They
  hold below scratch as well; every other rule stops at a scratch, tmp or temp folder.
- A deleting `find` gets the answer of a delete of what is in its start; a name test lifts all but drives and homes.
- An unknown variable, a delete that is not recursive and every other command are free."""

from __future__ import annotations

from typing import List, Tuple

REFUSED, FREE = "refused", "free"
REGISTRY = """"repos.app" = '/srv/code/our-app'
"remote_roots.gipsy" = ['/mnt/yancy/example-operator/keep', '~/builds/kept/*', # note
  '/home/someone/scratch/held']
"remote_roots.any" = '/data/everywhere'
[remote_roots]
"box.local" = ['D:\\media\\films']
"""
_H = "/home/someone"
ROWS: List[Tuple[str, str]] = [
    *[(f"ssh gipsy {c}", REFUSED) for c in (
        "rm -rf /", "rm -rf ~", "'rm -rf ~/'", '"rm -rf $HOME"', '"rm -rf \\$HOME/dev"', "'rm -rf ~/*'", "rm -rf /home",
        f"rm -rf {_H}", f"rm -rf {_H}/dev", "rm -rf /Users/other/Documents", "rm -rf /root", "rm -rf /mnt/yancy",
        "rm -rf /mnt/d", "rm -rf dev", "'cd ~ && rm -rf dev'", "'cd dev/our-app && rm -rf *'", "'cd dev; rm -rf our-app'",
        f"rm -rf {_H}/dev/our-app", "rm -rf ~/X/our-app", "'rm -rf ~/dev/OUR-APP/'", "rm -rf ~/dev/any-clone/.git",
        "rm -rf ~/dev/any-clone/.git/objects", "sudo rm -rf /home/someone/dev", "'sudo rm -r -f ~/Pictures'",
        "'bash -c \"rm -rf ~/dev\"'", "'ls; rm -rf ~/durable'", "'true && rm -fr ~/durable 2>/dev/null'",
        "rm -rf /mnt/yancy/example-operator/keep", "rm -rf /mnt/yancy/example-operator", "rm -rf ~/builds/kept", "rm -rf ~/builds/kept/one",
        "'rm -rf ~/builds/kept/*'", "rm -rf ~/scratch/held", "rm -rf ~/scratch", "'rm -rf ~/builds/*'", "rm -rf /data/everywhere", "rm -rf /data",
        "'rm -rf ~/scratch/x ~/dev'", "'Remove-Item -Recurse -Force C:\\Users\\someone'",
        "'powershell -NoProfile -Command \"Remove-Item -Recurse D:\\our-app\"'", "'rd /s /q D:\\dev\\our-app'", "'rd /s /q D:\\X'",
        "rm -rf /d/our-app", "'rm -rf /D/dev/our-app'", "rm -rf /e/", "rm -rf /c/Users/someone", "rm -rf /c/Users/someone/Documents",
        "'find ~/dev -delete'", "'find / -name x -delete'", "'find ~/dev/our-app -type f -exec rm -f {} +'",
        "\"ssh other 'rm -rf ~/dev'\"",
    )],
    *[(c, REFUSED) for c in (
        "ssh -p 22 -o BatchMode=yes me@gipsy 'rm -rf ~/dev'", "ssh -tt -p22 gipsy rm -rf dev", "ssh gipsy -p 22 rm -rf dev",
        "ssh -i key -- gipsy rm -rf dev", "ssh ssh://me@gipsy:22 rm -rf dev", "/usr/bin/ssh gipsy rm -rf dev",
        "ssh.exe gipsy rm -rf dev", "timeout 20 ssh GIPSY rm -rf ~/builds/kept", "ls && ssh gipsy rm -rf dev",
        "x=$(ssh gipsy 'rm -rf ~/dev')", "for h in a b; do ssh $h 'rm -rf ~/dev'; done", "bash -c \"ssh gipsy 'rm -rf ~/dev'\"",
        "ssh gipsy <<'EOF'\ncd dev\nrm -rf our-app\nEOF", "ssh gipsy bash <<EOF\nrm -rf ~/dev\nEOF", "ssh gipsy bash -s << EOF\nrm -rf ~/dev\nEOF",
        "ssh gipsy 'bash -s' <<-EOF\n\trm -rf ~/dev\n\tEOF", "cat <<EOF | ssh gipsy bash\nrm -rf ~/dev\nEOF",
        "ssh gipsy 'cd dev && bash' <<EOF\nrm -rf our-app\nEOF", "ssh gipsy bash <<< 'rm -rf ~/dev'", "echo 'rm -rf ~/dev' | ssh gipsy bash",
        "echo 'rm -rf ~/dev' | ssh gipsy", "echo 'rm -rf ~/dev' |& ssh gipsy", "echo 'rm -rf ~/dev' |\n  ssh gipsy bash", "ssh gipsy \\\n  rm -rf dev", "ssh box.local 'rm -rf D:/media'", "ssh box.local rm -rf /d/media/films",
        "ssh gipsy-lan rm -rf ~/builds/kept", "ssh me@GIPSY.local rm -rf ~/builds/kept", "ssh unimatrix-control-gipsy rm -rf ~/builds/kept",
        "ssh -o HostName=10.77.0.2 -o BatchMode=yes gipsy rm -rf ~/builds/kept", "ssh -oHostName=gipsy box rm -rf ~/builds/kept",
        "ssh gipsy powershell -Command - <<EOF\nRemove-Item -Recurse -Force ~/dev\nEOF",
    )],
    *[(f"ssh gipsy {c}", FREE) for c in (
        "", "ls ~/dev", "rm -rf ~/scratch/job", "rm -rf /tmp/x", "'rm -rf /tmp/clone/.git'", "rm -rf ~/builds/mine",
        "rm -rf ~/dev/our-app/node_modules", "'cd dev/our-app && rm -rf build'", "rm ~/note.txt", "'rm -f ~/dev/x'",
        "'rm -rf $JOB'", "rm -rf ~/dev/somebody-elses", "'echo \"rm -rf ~/dev\"'", "'git -C ~/dev/our-app reset --hard'",
        "'find ~/dev -name \"*.pyc\" -delete'", "'find ~/dev -name x'", "'find ~/scratch/x -delete'", "'cat > note' <<EOF\nrm -rf ~/dev\nEOF",
        "rm -rf /mnt/yancy/example-operator/other", "rm -rf ~/builds/kept/one/deep", "'Remove-Item ~/note.txt'", "docker rm -f box",
    )],
    *[(c, FREE) for c in (
        "ssh", "ssh -V", "ssh other rm -rf ~/builds/kept", "ssh gipsyx rm -rf ~/builds/kept", "ssh -o User=gipsy other rm -rf ~/builds/kept", "ssh other rm -rf ~/scratch", "ssh other 'rm -rf ~/builds/*'", "ssh gipsy ls && rm -rf /srv/none/x", "ssh gipsy < rm",
        "echo 'rm -rf ~/dev'; ssh gipsy", "echo 'ssh gipsy rm -rf dev'", "ssh-keygen -R rm", "scp -r x gipsy:rm", "git commit -m 'ssh rm -rf ~'",
        "ssh gipsy <<EOF\nrm -rf ~/dev",
    )],
]
