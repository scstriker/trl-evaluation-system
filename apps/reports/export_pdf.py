"""由镜像中的系统 Python 调用 LibreOffice，刷新目录后导出 PDF。"""

import os
import sys
from pathlib import Path

import uno
import officehelper
from com.sun.star.beans import PropertyValue
from com.sun.star.document.MacroExecMode import NEVER_EXECUTE
from com.sun.star.document.UpdateDocMode import NO_UPDATE


def property_value(name, value):
    prop = PropertyValue()
    prop.Name = name
    prop.Value = value
    return prop


def export(source, destination):
    os.environ["XDG_CONFIG_HOME"] = str(source.parent / "lo-profile")
    os.environ["UNO_PATH"] = "/usr/bin"
    os.environ["SAL_USE_VCLPLUGIN"] = "svp"
    context = officehelper.bootstrap()
    desktop = context.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", context)
    options = (
        property_value("Hidden", True),
        property_value("MacroExecutionMode", NEVER_EXECUTE),
        property_value("UpdateDocMode", NO_UPDATE),
    )
    document = None
    try:
        document = desktop.loadComponentFromURL(uno.systemPathToFileUrl(str(source)), "_blank", 0, options)
        indexes = document.getDocumentIndexes()
        for index in range(indexes.getCount()):
            indexes.getByIndex(index).update()
        document.storeToURL(destination.as_uri(), (property_value("FilterName", "writer_pdf_Export"),))
    finally:
        if document is not None:
            document.close(True)
        desktop.terminate()


if __name__ == "__main__":
    export(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
