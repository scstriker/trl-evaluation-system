"""用 Word 打开企业模板、保存后再跑校验与拆分（模拟企业 Word 编辑）。"""

import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

TEMPLATE = BASE / "data" / "templates" / "enterprise" / "企业报告材料-模板.docx"


def main() -> int:
    if sys.platform != "win32":
        print("跳过：仅 Windows + Word 可运行")
        return 0
    if not TEMPLATE.is_file():
        print(f"缺少模板：{TEMPLATE}")
        return 1

    import pythoncom
    import win32com.client

    from apps.reports import docx_merge

    pythoncom.CoInitialize()
    word = None
    try:
        word = win32com.client.DispatchEx("Word.Application")
        word.Visible = False
        word.DisplayAlerts = 0
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "package.docx"
            work.write_bytes(TEMPLATE.read_bytes())
            doc = word.Documents.Open(str(work), ReadOnly=False, AddToRecentFiles=False, Visible=False)
            try:
                doc.Save()
            finally:
                doc.Close(False)
            payload = work.read_bytes()
    finally:
        if word is not None:
            word.Quit()
        pythoncom.CoUninitialize()

    docx_merge.validate_package_docx(payload)
    chapters, apps = docx_merge.split_package_docx(payload)
    assert apps is not None, "附录 A 锚点未找到"
    print("OK: Word 保存后校验与拆分通过")
    print(f"  chapters bytes={len(chapters)} appendices bytes={len(apps)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())