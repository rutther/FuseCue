"""Fixed offline PG client closure recipe; stdlib-only for the bootstrap.

Only used by a publisher-signed capability. Libraries stay in an isolated prefix
and use their own copied loader, without replacing the Python image's libc/SSL.
No passwords, arbitrary build args, URLs, package managers, or host file copies.
"""
import json

CAPABILITY = 'pg-backup-client-v1'

COLLECT = r'''set -eu
mkdir -p /siteos-pg/tree /siteos-pg/bin
case "${PG_MAJOR:-}" in ''|*[!0-9]*) exit 1;; esac
safe_path() {
  printf '%s\n' "$1" | LC_ALL=C grep -Eq '^/[A-Za-z0-9_./+-]+$'
  case "$1" in */../*|*/./*) exit 1;; esac
}
for tool in pg_dump pg_restore; do
  binary=$(readlink -f "/usr/lib/postgresql/$PG_MAJOR/bin/$tool")
  safe_path "$binary"
  dependencies=$(ldd "$binary")
  case "$dependencies" in *'not found'*) exit 1;; esac
  loader=''
  : > /siteos-pg/directories
  for library in $(printf '%s\n' "$dependencies" | awk '/=>/ {if ($3 ~ /^\//) print $3} $1 ~ /^\// {print $1}'); do
    safe_path "$library"
    case "$library" in /usr/lib/*|/lib/*|/lib64/*) ;; *) exit 1;; esac
    cp --parents -L "$library" /siteos-pg/tree/
    dirname "$library" >> /siteos-pg/directories
    case "$library" in */ld-linux*.so*) loader=$library;; esac
  done
  test -n "$loader"
  cp --parents -L "$binary" /siteos-pg/tree/
  directories=$(LC_ALL=C sort -u /siteos-pg/directories | sed 's|^|/opt/siteos-pg/tree|' | paste -sd ':' -)
  test -n "$directories"
  printf '#!/bin/sh\nexec "%s" --library-path "%s" "%s" "$@"\n' "/opt/siteos-pg/tree$loader" "$directories" "/opt/siteos-pg/tree$binary" > "/siteos-pg/bin/$tool"
  chmod 0555 "/siteos-pg/bin/$tool"
done
rm /siteos-pg/directories
chmod -R go-w /siteos-pg
cd /siteos-pg
find bin tree -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > SHA256SUMS
chmod 0444 SHA256SUMS
'''


def stage(postgres_image):
    # The image reference has already been validated by the signed bundle.
    return 'FROM ' + postgres_image + ' AS siteos_pg_client\nRUN ' + json.dumps(
        ['/bin/sh', '-ec', COLLECT], ensure_ascii=True) + '\n'


VERIFY = r'''import shlex, subprocess
from pathlib import Path
for name in ('pg_dump', 'pg_restore'):
    wrapper = Path('/opt/siteos-pg/bin/' + name).read_text().splitlines()
    assert wrapper[0] == '#!/bin/sh'
    arguments = shlex.split(wrapper[1])
    assert arguments[0] == 'exec' and arguments[-1] == '$@'
    command = arguments[1:-1]
    assert command[0].startswith('/opt/siteos-pg/tree/')
    result = subprocess.run([command[0], '--list', *command[1:]], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0
    resolved = []
    for line in result.stdout.splitlines():
        if '=>' in line:
            target = line.split('=>', 1)[1].strip().split()[0]
            assert target.startswith('/opt/siteos-pg/tree/'), 'PG dependency escaped pinned closure'
            resolved.append(target)
    assert len(resolved) >= 3
'''

RUNTIME = '''COPY --from=siteos_pg_client /siteos-pg/ /opt/siteos-pg/
ENV PATH=/opt/siteos-pg/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin
RUN cd /opt/siteos-pg && sha256sum -c SHA256SUMS && /opt/siteos-pg/bin/pg_dump --version && /opt/siteos-pg/bin/pg_restore --version
''' + 'RUN ' + json.dumps(['/usr/local/bin/python', '-I', '-c', VERIFY]) + '\n'
