"""Read-only inventory CLI. Root selections are administrator configuration."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
from .storage import StorageRegistry, StorageError


def main():
    parser = argparse.ArgumentParser(description='Read target-side allowlisted storage without creating files.')
    parser.add_argument('--instance-id', required=True)
    parser.add_argument('--root', nargs=2, action='append', metavar=('TARGET_ID', 'ABSOLUTE_PATH'), required=True)
    args = parser.parse_args()
    roots = dict(args.root)
    if len(roots) != len(args.root):
        parser.error('Storage target IDs must be unique.')
    try:
        registry = StorageRegistry(args.instance_id, {key: Path(value) for key, value in roots.items()})
        print(json.dumps({'scope': 'read-only target storage inventory; not installation or reservation',
                          'targets': [asdict(row) for row in registry.inventory()]}, ensure_ascii=False))
    except (StorageError, OSError):
        parser.exit(1, 'Storage inventory unavailable; verify the configured target roots.\n')


if __name__ == '__main__':
    main()
