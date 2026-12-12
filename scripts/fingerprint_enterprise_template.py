"""输出企业报告材料模板的 SHA-256 与大小，便于与生产/下载接口比对。"""

import hashlib
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
TEMPLATE = BASE / "data" / "templates" / "enterprise" / "企业报告材料-模板.docx"
OVERVIEW = BASE / "data" / "templates" / "enterprise" / "项目概况-模板.docx"


def fingerprint(path: Path) -> dict:
    data = path.read_bytes()
    return {
        "path": str(path),
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def main():
    for path in (TEMPLATE, OVERVIEW):
        if not path.is_file():
            print(f"MISSING: {path}", file=sys.stderr)
            continue
        info = fingerprint(path)
        print(f"{path.name}\tsize={info['bytes']}\tsha256={info['sha256']}")


if __name__ == "__main__":
    main()