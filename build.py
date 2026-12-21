"""用隔离的临时目录构建 Windows 可携带版，保留库文件和许可声明。"""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from importlib.metadata import distribution
from pathlib import Path

from pagefold import FILE_VERSION, RELEASE_VERSION

ROOT = Path(__file__).resolve().parent
NAME = "PageFold"


def version_resource(work: Path) -> Path:
    """Windows 的数字版本用于文件比较，字符串产品版本保留预览批次。"""
    if not re.fullmatch(r"\d+\.\d+\.\d+-preview\.C\d+", RELEASE_VERSION) or any(
        type(part) is not int or not 0 <= part <= 65535 for part in FILE_VERSION
    ):
        raise ValueError("发行版本无效。")
    numeric = ".".join(map(str, FILE_VERSION))
    target = work / "version.txt"
    target.write_text(
        f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={FILE_VERSION!r}, prodvers={FILE_VERSION!r},
    mask=0x3f, flags=0x2, OS=0x40004, fileType=1, subtype=0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('080404B0', [
      StringStruct('FileDescription', '叠页 PDF 便携预览版'),
      StringStruct('FileVersion', {numeric!r}),
      StringStruct('InternalName', 'PageFold'),
      StringStruct('OriginalFilename', 'PageFold.exe'),
      StringStruct('ProductName', '叠页 PDF'),
      StringStruct('ProductVersion', {RELEASE_VERSION!r})
    ])]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])
  ]
)""",
        encoding="utf-8",
    )
    return target


def dependencies() -> dict[str, str]:
    """与项目的固定依赖清单共用一个来源，避免引入新库后漏收声明。"""
    result: dict[str, str] = {}
    pins = (ROOT / "requirements.txt").read_text(encoding="utf-8-sig").splitlines()
    for line in pins:
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*==[A-Za-z0-9][A-Za-z0-9.+_-]*", entry):
            raise ValueError("构建依赖必须按 包名==版本 固定。")
        name, version = entry.split("==")
        if name in result:
            raise ValueError(f"重复的构建依赖 {name}")
        result[name] = version
    if not {"cryptography", "cffi", "pycparser"} <= result.keys():
        raise ValueError("依赖清单缺少 PDF 密码处理组件。")
    result["PyInstaller"] = distribution("PyInstaller").version
    return result


def create_icon(work: Path) -> Path:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtWidgets import QApplication

    from pagefold.visual import LOGO, svg

    app = QApplication([])
    target = work / "PageFold.ico"
    if not svg(LOGO, 256, 256, 1).save(str(target), "ICO"):
        raise RuntimeError("生成程序图标失败。")
    app.quit()
    return target


def include_notices(bundle: Path) -> None:
    notices = bundle / "licenses"
    shutil.copytree(ROOT / "licenses", notices)
    shutil.copyfile(ROOT / "tessdata" / "LICENSE", notices / "tessdata_fast-LICENSE.txt")
    shutil.copyfile(Path(sys.base_prefix) / "LICENSE.txt", notices / "Python.txt")
    lines = [
        f"叠页 PDF {RELEASE_VERSION}",
        "Qt、PySide6 与 Shiboken6 以动态库方式提供，采用 LGPL-3.0。",
        "https://download.qt.io/archive/qt/6.12/6.12.1/single/",
        "https://download.qt.io/official_releases/QtForPython/pyside6/",
        "许可文本及第三方声明见本目录所附文件。以下清单包含运行依赖及构建工具。",
        f"Python {sys.version.split()[0]}",
        "Tesseract tessdata_fast 4.1.0 · chi_sim / eng · https://github.com/tesseract-ocr/tessdata_fast/tree/4.1.0",
        "",
    ]
    for name, expected in dependencies().items():
        package = distribution(name)
        if package.version != expected:
            raise RuntimeError(f"{name} 需要 {expected}，当前版本为 {package.version}。")
        lines.append(f"{name} {package.version}")
        copied = 0
        for resource in package.files or []:
            folded = resource.as_posix().lower()
            if ".dist-info/licenses/" not in folded and not folded.endswith(
                (
                    ".dist-info/license",
                    ".dist-info/license.txt",
                    ".dist-info/copying",
                    ".dist-info/licence.rst",
                    ".dist-info/licence.python",
                )
            ):
                continue
            if (
                resource.is_absolute()
                or ".." in resource.parts
                or not resource.parts[0].lower().endswith(".dist-info")
            ):
                raise ValueError(f"{name} 的许可文件路径无效。")
            target = notices / name / Path(*resource.parts[1:])
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(resource.locate(), target)
            if not target.stat().st_size:
                raise RuntimeError(f"{name} 的许可文件为空。")
            copied += 1
        if not copied:
            raise RuntimeError(f"没有找到 {name} 的许可文件，已停止打包。")
    (notices / "NOTICE.txt").write_text("\n".join(lines), encoding="utf-8-sig")


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _publish(work: Path, bundle: Path, destination: Path) -> None:
    executable = bundle / "PageFold.exe"
    if (
        not executable.is_file()
        or not executable.stat().st_size
        or not (bundle / "_internal").is_dir()
    ):
        raise RuntimeError("便携版缺少可执行文件或运行库目录。")
    release = destination / NAME
    base = f"{NAME}-{RELEASE_VERSION}"
    if release.exists():
        release = destination / base
    suffix = ""
    if (
        release.exists()
        or (destination / f"{base}-win64.zip").exists()
        or (destination / f"{base}-SHA256.txt").exists()
    ):
        suffix = "-" + work.name
        release = destination / f"{base}{suffix}"
    archive = Path(
        shutil.make_archive(str(work / f"{base}-win64{suffix}"), "zip", bundle.parent, NAME)
    )
    with zipfile.ZipFile(archive) as packed:
        broken = packed.testzip()
        if broken is not None:
            raise RuntimeError(f"压缩包校验失败，文件 {broken} 已损坏。")
    digest = _digest(archive)
    sums = work / f"{base}{suffix}-SHA256.txt"
    sums.write_text(
        f"{digest}  {archive.name}\n{_digest(bundle / 'PageFold.exe')}  {release.name}/PageFold.exe\n",
        encoding="ascii",
    )
    bundle.rename(release)
    archive.rename(destination / archive.name)
    sums.rename(destination / sums.name)
    print(f"{release / 'PageFold.exe'}\n{destination / archive.name}\nSHA256  {digest}")


def build(destination: Path | None = None) -> None:
    if sys.platform != "win32" or sys.maxsize < 2**32:
        raise RuntimeError("请在 Windows x64 的 64 位 Python 环境中构建。")
    if destination is None:
        destination = ROOT / "dist"
    destination = destination.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    # 临时目录与输出放在同一卷，完成校验后才将文件移动到用户可见的位置。
    with tempfile.TemporaryDirectory(dir=destination) as folder:
        work = Path(folder)
        bundle = work / "release" / NAME
        # 先验证版本和声明，避免等到冻结所有模块之后才发现缺少许可。
        notices = work / "metadata"
        include_notices(notices)
        command = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--windowed",
            "--onedir",
            "--name",
            NAME,
            "--icon",
            str(create_icon(work)),
            "--version-file",
            str(version_resource(work)),
            "--noupx",
            "--specpath",
            str(work),
            "--workpath",
            str(work / "work"),
            "--distpath",
            str(work / "release"),
            "--collect-all",
            "pypdfium2_raw",
            "--add-data",
            f"{ROOT / 'tessdata'};tessdata",
            "--add-binary",
            f"{distribution('tesserocr').locate_file('tesserocr.libs')}/*.dll;tesserocr.libs",
            "--collect-data",
            "docx",
            "--collect-data",
            "pptx",
            "--exclude-module",
            "tkinter",
            "--exclude-module",
            "PySide6.QtNetwork",
            "--exclude-module",
            "PySide6.QtQml",
            "--exclude-module",
            "PySide6.QtQuick",
            "--log-level",
            "WARN",
            str(ROOT / "main.py"),
        ]
        subprocess.run(command, check=True, timeout=600, cwd=ROOT)
        (notices / "licenses").rename(bundle / "licenses")
        _publish(work, bundle, destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="构建叠页 PDF Windows x64 便携版")
    parser.add_argument("--output", type=Path, help="发行目录，默认使用项目下的 dist")
    build(parser.parse_args().output)
