"""辅助文件的识别规则。类别键用于配置和报告，与界面显示文字独立。"""

import re
from pathlib import Path


CATEGORY_LABELS = {
    "scripts": "脚本",
    "web": "网页与样式",
    "interfaces": "接口定义",
    "build": "构建规则",
    "resources": "资源脚本",
    "latex": "LaTeX 排版源码",
}

# 类型名称、所属板块、扩展名。
EXTENDED_TYPES = {
    "shell": ("Shell", "scripts", (".sh", ".bash")),
    "batch": ("Windows 批处理", "scripts", (".bat", ".cmd")),
    "perl": ("Perl", "scripts", (".pl", ".pm")),
    "sql": ("SQL", "scripts", (".sql",)),
    "vs-macro": ("旧版 Visual Studio 宏", "scripts", (".dsm",)),
    "installscript": ("InstallScript", "scripts", (".rul",)),
    "html": ("HTML", "web", (".htm", ".html")),
    "css": ("CSS", "web", (".css",)),
    "htc": ("HTML 组件", "web", (".htc",)),
    "idl": ("IDL / ODL", "interfaces", (".idl", ".odl")),
    "thrift": ("Thrift", "interfaces", (".thrift",)),
    "make": ("Make / NMAKE", "build", (".mak", ".mk")),
    "rc": ("Windows 资源脚本", "resources", (".rc", ".rc2", ".rc3", ".rcm", ".hm")),
    "fd": ("资源包含文件", "resources", (".fd",)),
    "tex": ("LaTeX 文档 / 模板 (.tex)", "latex", (".tex",)),
    "sty": ("LaTeX 样式包 (.sty)", "latex", (".sty",)),
}

EXTENDED_BY_SUFFIX = {
    suffix: language
    for language, (_, _, suffixes) in EXTENDED_TYPES.items()
    for suffix in suffixes
}
NON_SOURCE_SUFFIXES = {
    "document": frozenset(".txt .md .rst .lic .utf .odt .chm .hhc .hhk .hhp .cnt .fts .hie .hlp .hpj".split()),
    "configuration": frozenset(".sln .vcproj .csproj .def .reg .rgs .rgm .settings .lst .sample .conf .hin .in .ini .json .toml .yaml .yml .resx".split()),
    "media": frozenset(".jpg .jpeg .png .bmp .dib .ico .cur .gif .avi .wav .svg".split()),
    "artifact": frozenset(".class .exe .res .mdb .tcs .wpc .dll .dylib .pyd .pyz .so .whl .zip .rar .7z".split()),
}
ISSUE_TYPE_LABELS = {
    "source": "常规源码",
    **CATEGORY_LABELS,
    "document": "文档与模板",
    "configuration": "工程与配置",
    "media": "图片与媒体",
    "artifact": "编译产物与数据",
    "unknown": "其他类型",
}
_INTERPRETER = re.compile(
    rb"^#![ \t]*(?:(?:[^ \t\r\n]*/)?env[ \t]+(?:-S[ \t]+)?)?"
    rb"(?:[^ \t\r\n]*/)?(perl(?:[0-9.]+)?|bash|sh|dash|ksh|zsh)(?=[ \t\r\n]|$)"
)


def category_for(language: str) -> str:
    return EXTENDED_TYPES[language][1] if language in EXTENDED_TYPES else "source"


def extended_type(path: Path) -> str | None:
    if path.name.lower() in {"makefile", "gnumakefile"}:
        return "make"
    return EXTENDED_BY_SUFFIX.get(path.suffix.lower())


def non_source_type(path: Path) -> str | None:
    name = path.name.lower()
    suffix = path.suffix.lower()
    if name in {"readme", "license", "command_template"} or (
        suffix in {".htm", ".html"} and path.stem.lower() in {"readme", "license"}
    ):
        return "document"
    if name in {
        ".gitignore", ".gitattributes", ".gitmodules",
        ".cvsignore", ".editorconfig", ".flake8", "__base__", "required_gen_version",
    }:
        return "configuration"
    return next((kind for kind, suffixes in NON_SOURCE_SUFFIXES.items() if suffix in suffixes), None)


def shebang_type(first_line: bytes) -> str | None:
    match = _INTERPRETER.match(first_line.removeprefix(b"\xef\xbb\xbf"))
    if match:
        return "perl" if match[1].startswith(b"perl") else "shell"
    return None
