"""
配置模块 - 从YAML文件加载配置
"""
import os
import re
import shlex
import shutil
try:
    import yaml
except ModuleNotFoundError:
    yaml = None
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any, List, Optional, Sequence


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _parse_yaml_scalar(raw: str) -> Any:
    text = raw.strip()
    if text in ("", "~", "null", "Null", "NULL"):
        return None
    if text in ("true", "True", "TRUE"):
        return True
    if text in ("false", "False", "FALSE"):
        return False
    if (len(text) >= 2 and text[0] == '"' and text[-1] == '"'):
        return bytes(text[1:-1], "utf-8").decode("unicode_escape")
    if (len(text) >= 2 and text[0] == "'" and text[-1] == "'"):
        return text[1:-1].replace("''", "'")
    if re.fullmatch(r"[+-]?\d+", text):
        return int(text)
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?", text):
        return float(text)
    return text


def _load_simple_yaml(text: str) -> dict:
    """无 PyYAML 依赖时的轻量 YAML 子集解析器（覆盖 config.yaml 全部语法）。"""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    root: dict = {}
    stack: List[tuple[int, Any]] = [(-1, root)]
    i = 0
    while i < len(lines):
        raw_line = lines[i]
        cleaned = _strip_yaml_comment(raw_line).rstrip()
        if not cleaned.strip():
            i += 1
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        stripped = cleaned.lstrip(" ")

        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        container = stack[-1][1]

        if stripped.startswith("- "):
            item = _parse_yaml_scalar(stripped[2:])
            if isinstance(container, list):
                container.append(item)
            i += 1
            continue

        if ":" not in stripped:
            i += 1
            continue

        # 支持带引号的键名，如 "Jump/Branch": 1.5
        if stripped[0] in ('"', "'"):
            quote = stripped[0]
            end_q = stripped.find(quote, 1)
            key = stripped[1:end_q]
            rest = stripped[end_q + 1:].lstrip()
            val_raw = rest[1:].strip() if rest.startswith(":") else ""
        else:
            key, val_raw = stripped.split(":", 1)
            key = key.strip()
            val_raw = val_raw.strip()

        if val_raw in ("|", "|-", ">", ">-"):
            block_lines: List[str] = []
            i += 1
            block_indent: Optional[int] = None
            while i < len(lines):
                nxt = lines[i]
                if not nxt.strip():
                    block_lines.append("")
                    i += 1
                    continue
                nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                if nxt_indent <= indent:
                    break
                if block_indent is None:
                    block_indent = nxt_indent
                block_lines.append(nxt[block_indent:])
                i += 1
            while block_lines and block_lines[-1] == "":
                block_lines.pop()
            joined = "\n".join(block_lines) + ("\n" if val_raw in ("|", ">") else "")
            if isinstance(container, dict):
                container[key] = joined
            continue

        if val_raw == "":
            # 预看下一条非空非注释行，决定创建 list 还是 dict
            j = i + 1
            next_is_list = False
            while j < len(lines):
                probe = _strip_yaml_comment(lines[j]).strip()
                if not probe:
                    j += 1
                    continue
                next_is_list = probe.startswith("- ")
                break
            child: Any = [] if next_is_list else {}
            if isinstance(container, dict):
                container[key] = child
            stack.append((indent, child))
            i += 1
            continue

        if isinstance(container, dict):
            container[key] = _parse_yaml_scalar(val_raw)
        i += 1
    return root
try:
    import tkinter.font as tkfont
except Exception:
    tkfont = None


@dataclass
class TimeoutConfig:
    """超时配置"""
    compile: int = 60
    mars: int = 10
    gcc_compile: int = 30
    gcc_run: int = 120
    java_compile: int = 120
    cmake_configure: int = 120
    cmake_build: int = 600


@dataclass
class ParallelConfig:
    """并行配置"""
    max_workers: int = 4


@dataclass
class ToolsConfig:
    """工具路径配置"""
    jdk_home: str = ""       # JDK安装目录，空则用PATH
    gcc_path: str = ""       # gcc/g++可执行文件路径
    cmake_path: str = ""
    # JVM 参数（用于运行 Compiler.jar / Mars.jar）。
    # 推荐：["-XX:ActiveProcessorCount=1", "-XX:+UseSerialGC"]
    java_options: List[str] = field(default_factory=list)
    clang_path: str = ""
    llvm_runtime: str = "tools/libsysy.ll"
    libsysy_c: str = "tools/libsysy.c"
    
    def _normalize(self, value) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            value = str(value)
        value = value.strip()
        if value.lower() in ("none", "null", "~"):
            return ""
        return value
    
    def _get_jdk_tool(self, name: str) -> str:
        jdk_home = self._normalize(self.jdk_home)
        if jdk_home:
            return str(Path(jdk_home) / "bin" / name)
        return shutil.which(name) or name

    def get_java(self) -> str:
        return self._get_jdk_tool("java")

    def get_java_options(self) -> List[str]:
        raw = self.java_options
        if raw is None:
            return []
        if isinstance(raw, str):
            raw = raw.strip()
            if not raw:
                return []
            try:
                return [p for p in shlex.split(raw, posix=(os.name != "nt")) if p.strip()]
            except ValueError:
                return [p for p in raw.split() if p.strip()]
        if isinstance(raw, Sequence):
            parts: List[str] = []
            for item in raw:
                if item is None:
                    continue
                text = str(item).strip()
                if text:
                    parts.append(text)
            return parts
        return [str(raw).strip()] if str(raw).strip() else []
    
    def get_javac(self) -> str:
        return self._get_jdk_tool("javac")
    
    def get_jar(self) -> str:
        return self._get_jdk_tool("jar")
    
    def get_gcc(self) -> str:
        gcc_path = self._normalize(self.gcc_path)
        return gcc_path if gcc_path else "g++"
    
    def get_cmake(self) -> str:
        cmake_path = self._normalize(self.cmake_path)
        return cmake_path if cmake_path else "cmake"

    def get_clang(self) -> str:
        return self._normalize(self.clang_path) or "clang"


@dataclass
class GuiConfig:
    """GUI配置"""
    window_width: int = 1000
    window_height: int = 750
    font_family: List[str] = field(default_factory=lambda: ["Consolas", "Monaco", "Courier New", "monospace"])
    font_size: int = 10
    _resolved_font: Optional[str] = field(default=None, repr=False)
    
    def get_font(self) -> str:
        """获取可用的字体（自动回落）"""
        if self._resolved_font:
            return self._resolved_font
        
        try:
            if tkfont is not None:
                available = set(tkfont.families())
                for font in self.font_family:
                    if font in available:
                        self._resolved_font = font
                        return font
        except Exception:
            pass
        
        # 默认回落
        self._resolved_font = self.font_family[-1] if self.font_family else "TkFixedFont"
        return self._resolved_font


@dataclass
class Config:
    """全局配置"""
    compiler_project_dir: str = "zips/"
    mars_jar: str = "MARS2025+.jar"
    c_header: str = ""
    instruction_weights: dict = field(default_factory=lambda: {
        "Division": 15,
        "Multiply": 5,
        "Jump/Branch": 2,
        "Memory": 3,
        "Others": 1,
    })
    timeout: TimeoutConfig = field(default_factory=TimeoutConfig)
    parallel: ParallelConfig = field(default_factory=ParallelConfig)
    tools: ToolsConfig = field(default_factory=ToolsConfig)
    gui: GuiConfig = field(default_factory=GuiConfig)
    
    _instance: Optional['Config'] = field(default=None, repr=False, init=False)
    
    @classmethod
    def load(cls, config_path: Optional[Path] = None) -> 'Config':
        """加载配置文件"""
        if config_path is None:
            config_path = Path(__file__).parent.parent / "config.yaml"
        
        if not config_path.exists():
            print(f"配置文件不存在: {config_path}，使用默认配置")
            return cls._create_default()
        
        try:
            text = config_path.read_text(encoding='utf-8')
            data = yaml.safe_load(text) if yaml is not None else _load_simple_yaml(text)
            return cls._from_dict(data or {})
        except Exception as e:
            print(f"加载配置文件失败: {e}，使用默认配置")
            return cls._create_default()
    
    @classmethod
    def _from_dict(cls, data: dict) -> 'Config':
        """从字典创建配置"""
        timeout_data = data.get('timeout', {})
        timeout = TimeoutConfig(
            compile=timeout_data.get('compile', 60),
            mars=timeout_data.get('mars', 5),
            gcc_compile=timeout_data.get('gcc_compile', 30),
            gcc_run=timeout_data.get('gcc_run', 120),
            java_compile=timeout_data.get('java_compile', 120),
            cmake_configure=timeout_data.get('cmake_configure', timeout_data.get('gcc_compile', 30)),
            cmake_build=timeout_data.get('cmake_build', max(timeout_data.get('gcc_compile', 30), 300))
        )
        
        gui_data = data.get('gui', {})
        font_family = gui_data.get('font_family', ["Consolas", "Monaco", "Courier New", "monospace"])
        if isinstance(font_family, str):
            font_family = [font_family]
        
        gui = GuiConfig(
            window_width=gui_data.get('window_width', 1000),
            window_height=gui_data.get('window_height', 750),
            font_family=font_family,
            font_size=gui_data.get('font_size', 10)
        )
        
        parallel_data = data.get('parallel', {})
        parallel = ParallelConfig(
            max_workers=parallel_data.get('max_workers', 4)
        )
        
        tools_data = data.get('tools', {})
        java_options = tools_data.get('java_options', tools_data.get('java_opts', []))
        if isinstance(java_options, str):
            java_options = java_options.strip()
            if java_options:
                try:
                    java_options = shlex.split(java_options, posix=(os.name != "nt"))
                except ValueError:
                    java_options = [p for p in java_options.split() if p.strip()]
            else:
                java_options = []
        elif java_options is None:
            java_options = []
        tools = ToolsConfig(
            jdk_home=tools_data.get('jdk_home', ''),
            gcc_path=tools_data.get('gcc_path', ''),
            cmake_path=tools_data.get('cmake_path', ''),
            java_options=java_options,
            clang_path=tools_data.get('clang_path', ''),
            llvm_runtime=tools_data.get('llvm_runtime', 'tools/libsysy.ll'),
            libsysy_c=tools_data.get('libsysy_c', 'tools/libsysy.c'),
        )
        
        return cls(
            compiler_project_dir=data.get('compiler_project_dir', 'zips/'),
            mars_jar=data.get('mars_jar', 'Mars.jar'),
            c_header=data.get('c_header', cls._default_c_header()),
            instruction_weights=data.get('instruction_weights', {
                "Division": 15,
                "Multiply": 5,
                "Jump/Branch": 2,
                "Memory": 3,
                "Others": 1,
            }),
            timeout=timeout,
            parallel=parallel,
            tools=tools,
            gui=gui
        )
    
    @classmethod
    def _create_default(cls) -> 'Config':
        """创建默认配置"""
        return cls(
            compiler_project_dir='zips/',
            mars_jar='Mars.jar',
            c_header=cls._default_c_header(),
            instruction_weights={
                "Division": 15,
                "Multiply": 5,
                "Jump/Branch": 2,
                "Memory": 3,
                "Others": 1,
            },
            timeout=TimeoutConfig(),
            parallel=ParallelConfig(),
            tools=ToolsConfig(),
            gui=GuiConfig()
        )
    
    @staticmethod
    def _default_c_header() -> str:
        return '''#include <stdio.h>
#include <stdlib.h>

int getint() {
    int x;
    scanf("%d", &x);
    return x;
}

'''
    
    @classmethod
    def get(cls) -> 'Config':
        """获取全局配置实例（单例）"""
        if cls._instance is None:
            cls._instance = cls.load()
        return cls._instance
    
    @classmethod
    def reload(cls, config_path: Optional[Path] = None) -> 'Config':
        """重新加载配置"""
        cls._instance = cls.load(config_path)
        return cls._instance


def get_config() -> Config:
    """获取配置"""
    return Config.get()
