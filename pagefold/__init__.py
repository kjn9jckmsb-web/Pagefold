"""叠页 PDF 本地文档工具。"""

# 侧栏在 208 像素内同时显示帮助入口和版本。发行包与文件属性使用完整预览标识。
_CORE = (2, 0, 0)
_BATCH = 6
_BASE = ".".join(map(str, _CORE))
VERSION = f"{_BASE} C{_BATCH}"
RELEASE_VERSION = f"{_BASE}-preview.C{_BATCH}"
FILE_VERSION = (*_CORE, 100 + _BATCH)
