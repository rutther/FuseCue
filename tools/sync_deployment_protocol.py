"""Generate the website's standalone control client from its canonical source."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
source = ROOT / 'tools/service_deployer/control_protocol.py'
target = ROOT / 'apps/crm/pluginhost/deployment_protocol.py'
body = source.read_bytes()
target.write_bytes(body)
(target.parent / 'DEPLOYMENT_PROTOCOL.json').write_text(json.dumps({'protocol': 1,
    'source': source.relative_to(ROOT).as_posix(), 'target': target.relative_to(ROOT).as_posix(),
    'sha256': hashlib.sha256(body).hexdigest(), 'scope': 'byte-identical stdlib-only transport; no engine/DB imports'},
    ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
print('Synchronized control protocol 1; no runtime or server changed.')
