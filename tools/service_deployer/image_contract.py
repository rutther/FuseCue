"""Pure-data checks for an exact locally built runtime image (no execution)."""
import re


def verify_image(row, image_id, labels):
    if (not re.fullmatch('sha256:[a-f0-9]{64}', image_id) or not isinstance(row, dict)
            or row.get('Id') != image_id or row.get('Os') != 'linux' or row.get('Architecture') != 'amd64'
            or row.get('Config', {}).get('User') != '10001:10001'
            or any(row.get('Config', {}).get('Labels', {}).get(key) != value for key, value in labels.items())):
        raise ValueError('运行镜像身份、平台或发行合同不匹配。')
    return row
