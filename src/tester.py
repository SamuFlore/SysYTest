"""
编译器测试器模块 - 支持多线程测试和多语言编译器
"""
import subprocess
import shutil
import json
import os
import hashlib
import zipfile
from pathlib import Path
from typing import Optional, Tuple, List
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import threading
import time

from .config import get_config
from .discovery import SYSY_2026_SUITE
from .models import TestCase, TestResult, TestStatus
from .utils import read_file_safe, compare_outputs


SUPPORTED_LANGUAGES = {"java", "c", "cpp"}
OBJECT_CODE_FILES = {
    "mips": ("mips.txt",),
    "llvm": ("llvm_ir.txt", "llvm_ir.ll"),
}

# 指令类型显示顺序
_CYCLE_BREAKDOWN_ORDER = ["Division", "Multiply", "Jump/Branch", "Memory", "Others"]


@dataclass
class CompilerConfig:
    """编译器项目配置 (从config.json读取)"""
    language: str = "java"
    object_code: str = "mips"


@dataclass
class TestTask:
    """测试任务
    
    注意：worker_id 由 _get_thread_worker_id 动态分配，
    确保每个线程有独立的工作目录，避免并行时文件冲突。
    """
    case: TestCase


class CompilerTester:
    """编译器测试器 - 支持多线程和多语言"""

    def __init__(self, project_dir: Path, test_dir: Path, instance_name: Optional[str] = None):
        self.config = get_config()
        self.project_dir = Path(project_dir).resolve()
        self.test_dir = Path(test_dir).resolve()
        self.instance_name = (instance_name or self.project_dir.name).strip() or "compiler"
        
        # Mars.jar 路径（优先使用配置，允许相对路径）
        mars_path = Path(self.config.mars_jar)
        if not mars_path.is_absolute():
            mars_path = (self.test_dir / mars_path).resolve()
        self.mars_jar = mars_path
        self.is_mars_2026 = self._detect_mars_2026(self.mars_jar)
        
        # 编译器配置和可执行文件路径
        self.compiler_config = self._load_compiler_config()

        # 编译器项目源码目录（兼容 zip 提交格式：Java 可能直接放在根目录）
        self.project_src_dir = self._resolve_project_src_dir()

        # 主工作目录（为多编译器实例隔离）
        safe_instance_name = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in self.instance_name)
        instance_key = hashlib.md5(f"{safe_instance_name}|{self.project_dir}".encode("utf-8")).hexdigest()[:10]
        self.work_dir = self.test_dir / ".tmp" / "compilers" / f"{safe_instance_name}_{instance_key}"
        self.work_dir.mkdir(parents=True, exist_ok=True)

        self.compiler_jar = self.work_dir / "Compiler.jar"  # Java
        self.compiler_exe = self.work_dir / ("Compiler.exe" if os.name == "nt" else "Compiler")  # C/C++
        
        # 线程本地存储
        self._local = threading.local()
        # 线程 -> worker_id 映射，避免并行线程复用同一 worker 目录导致互相覆盖
        self._worker_id_lock = threading.Lock()
        self._thread_worker_ids = {}
        self._next_worker_id = 0

    def _get_thread_worker_id(self, max_workers: int) -> int:
        """为当前线程分配一个稳定的 worker_id（0..max_workers-1）。
        
        每个线程首次调用时分配一个唯一 ID，后续调用返回相同 ID。
        这确保了同一线程始终使用同一个工作目录，避免并行时文件冲突。
        
        注意：依赖 ThreadPoolExecutor 的线程数不超过 max_workers 的假设。
        """
        tid = threading.get_ident()
        cached = self._thread_worker_ids.get(tid)
        if cached is not None:
            return cached
        with self._worker_id_lock:
            cached = self._thread_worker_ids.get(tid)
            if cached is not None:
                return cached
            worker_id = self._next_worker_id
            self._next_worker_id = (self._next_worker_id + 1) % max_workers
            self._thread_worker_ids[tid] = worker_id
            return worker_id

    def allocate_worker_id(self, max_workers: int) -> int:
        """为当前线程分配 worker_id（用于多编译器/全局线程池场景）。"""
        return self._get_thread_worker_id(max_workers)
    
    @staticmethod
    def _detect_mars_2026(mars_jar: Path) -> bool:
        """检测是否为 2026 课程定制版 MARS 4.6（支持 --no-copyright 与 JSON 统计）。"""
        if not mars_jar.is_file():
            return False
        try:
            with zipfile.ZipFile(mars_jar, "r") as zf:
                manifest = zf.read("META-INF/MANIFEST.MF").decode("utf-8", errors="replace")
                return "io.github.dpetersanderson.mars.Mars" in manifest
        except Exception:
            return False

    def _load_compiler_config(self) -> CompilerConfig:
        """从编译器项目读取config.json（兼容 2026 camelCase 与 2025 空格键名）。"""
        config_path = self.project_dir / "src" / "config.json"
        if not config_path.exists():
            # 尝试项目根目录
            config_path = self.project_dir / "config.json"
        
        if config_path.exists():
            try:
                with open(config_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                lang = str(
                    data.get("programmingLanguage")
                    or data.get("programming language")
                    or "java"
                ).strip().lower()
                obj_code = str(
                    data.get("objectCode")
                    or data.get("object code")
                    or "mips"
                ).strip().lower()
                if obj_code in ("llvm ir", "llvm_ir", "llvm-ir"):
                    obj_code = "llvm"
                return CompilerConfig(language=lang, object_code=obj_code)
            except Exception as e:
                print(f"读取config.json失败: {e}，使用默认Java")
        
        return CompilerConfig()

    def _resolve_project_src_dir(self) -> Path:
        """解析源码根目录。

        - Java zip 提交可能直接在项目根目录放置 Compiler.java（不再有 src/）
        - 其他情况优先使用 src/
        """
        src_dir = self.project_dir / "src"
        if self.compiler_config.language == "java":
            if (self.project_dir / "Compiler.java").exists():
                return self.project_dir
            if src_dir.exists():
                return src_dir
            return self.project_dir

        if src_dir.exists():
            return src_dir
        return self.project_dir
    
    def get_compiler_language(self) -> str:
        """获取编译器语言"""
        return self.compiler_config.language
    
    def _get_worker_dir(self, worker_id: int) -> Path:
        """获取工作线程的独立目录"""
        worker_dir = self.work_dir / f"worker_{worker_id}"
        worker_dir.mkdir(parents=True, exist_ok=True)
        return worker_dir
    
    def compile_project(self) -> Tuple[bool, str]:
        """根据语言编译项目"""
        lang = self.compiler_config.language
        if lang not in SUPPORTED_LANGUAGES:
            return False, f"不支持的编程语言: {lang}，仅支持: {', '.join(SUPPORTED_LANGUAGES)}"
        if self.compiler_config.object_code not in OBJECT_CODE_FILES:
            return False, f"不支持的目标代码: {self.compiler_config.object_code}，仅支持 MIPS 和 LLVM IR"
        
        if lang == "java":
            return self.compile_java_project()
        elif lang in ("c", "cpp"):
            return self.compile_c_cpp_project()
        
        return False, f"未知语言: {lang}"
    
    def compile_java_project(self) -> Tuple[bool, str]:
        """编译Java编译器项目为jar包"""
        if not self.project_src_dir.exists():
            return False, f"找不到源码目录: {self.project_src_dir}"
        
        java_files = list(self.project_src_dir.rglob("*.java"))
        if not java_files:
            return False, "找不到Java源文件"
        
        # 创建临时编译目录（清空旧 class 避免残留）
        build_dir = self.work_dir / "build"
        if build_dir.exists():
            shutil.rmtree(build_dir, ignore_errors=True)
        build_dir.mkdir(parents=True, exist_ok=True)
        
        tools = self.config.tools
        
        try:
            # 1. 编译 Java 文件（严格检查 Java 17 语法兼容性）
            cmd = [
                tools.get_javac(),
                "--release", "17",
                "-encoding", "UTF-8",
                "-d", str(build_dir),
            ] + [str(f) for f in sorted(java_files)]
            result = subprocess.run(
                cmd, capture_output=True, text=True, errors="replace",
                timeout=self.config.timeout.java_compile
            )
            if result.returncode != 0:
                return False, f"编译失败:\n{result.stderr}"
            
            # 2. 创建 MANIFEST.MF
            manifest_path = build_dir / "MANIFEST.MF"
            manifest_path.write_text("Main-Class: Compiler\n", encoding='utf-8')
            
            # 3. 打包为 jar
            jar_cmd = [tools.get_jar(), "cfm", str(self.compiler_jar), str(manifest_path), "-C", str(build_dir), "."]
            jar_result = subprocess.run(jar_cmd, capture_output=True, text=True, errors="replace", timeout=30)
            if jar_result.returncode != 0:
                return False, f"打包jar失败:\n{jar_result.stderr}"
            
            return True, f"[Java] 成功编译 {len(java_files)} 个文件 -> Compiler.jar"
        
        except subprocess.TimeoutExpired:
            return False, "编译超时"
        except FileNotFoundError as e:
            return False, f"找不到命令: {e.filename}，请确保已安装JDK并配置PATH或在config.yaml中指定路径"
        except Exception as e:
            return False, str(e)
    
    def compile_c_cpp_project(self) -> Tuple[bool, str]:
        """编译C/C++编译器项目为可执行文件"""
        if not self.project_src_dir.exists():
            return False, f"找不到源码目录: {self.project_src_dir}"
        
        lang = self.compiler_config.language
        tools = self.config.tools
        cmake_lists = None
        for p in [self.project_dir / "CMakeLists.txt", self.project_src_dir / "CMakeLists.txt"]:
            if p.exists():
                cmake_lists = p
                break
        
        if cmake_lists is not None:
            build_dir = self.work_dir / "cmake_build"
            build_dir.mkdir(parents=True, exist_ok=True)
            cache_path = build_dir / "CMakeCache.txt"
            
            cmake = tools.get_cmake()
            cmake_exists = False
            try:
                cmake_path = Path(cmake)
                if cmake_path.is_absolute() or (("\\" in cmake) or ("/" in cmake)):
                    cmake_exists = cmake_path.exists()
                else:
                    cmake_exists = shutil.which(cmake) is not None
            except Exception:
                cmake_exists = False
            
            if not cmake_exists:
                return False, f"找不到命令: {cmake}，请确保已安装CMake并配置PATH或在config.yaml中指定路径"
            
            configured_gcc_path = getattr(tools, "gcc_path", "")
            if hasattr(tools, "_normalize"):
                configured_gcc_path = tools._normalize(configured_gcc_path)
            cxx = tools.get_gcc()
            use_cxx_compiler = bool(configured_gcc_path)
            cxx_for_cmake = configured_gcc_path
            
            guessed_c_compiler = None
            if use_cxx_compiler:
                try:
                    cxx_path = Path(cxx_for_cmake)
                    if cxx_path.is_absolute() and cxx_path.exists():
                        lower_name = cxx_path.name.lower()
                        if lower_name in ("g++.exe", "g++"):
                            gcc_name = "gcc.exe" if lower_name.endswith(".exe") else "gcc"
                            gcc_path = cxx_path.with_name(gcc_name)
                            if gcc_path.exists():
                                guessed_c_compiler = str(gcc_path)
                except Exception:
                    guessed_c_compiler = None
            
            if guessed_c_compiler is None and use_cxx_compiler and cxx_for_cmake.lower() in ("g++", "g++.exe"):
                guessed_c_compiler = "gcc"
            
            generator = None
            if not cache_path.exists() and shutil.which("ninja") is not None:
                generator = "Ninja"
            
            configure_cmd = [cmake]
            if generator:
                configure_cmd += ["-G", generator]
            configure_cmd += ["-S", str(cmake_lists.parent), "-B", str(build_dir), "-DCMAKE_BUILD_TYPE=Release"]
            if use_cxx_compiler:
                configure_cmd.append(f"-DCMAKE_CXX_COMPILER={cxx_for_cmake}")
            if guessed_c_compiler:
                configure_cmd.append(f"-DCMAKE_C_COMPILER={guessed_c_compiler}")
            
            add_utf8_flag = False
            if os.name == "nt":
                if not use_cxx_compiler:
                    add_utf8_flag = True
                else:
                    try:
                        compiler_name = Path(cxx_for_cmake).name.lower()
                    except Exception:
                        compiler_name = str(cxx_for_cmake).lower()
                    if compiler_name in ("cl.exe", "cl", "clang-cl.exe", "clang-cl"):
                        add_utf8_flag = True
            
            if add_utf8_flag:
                utf8_flags = "/utf-8 /source-charset:utf-8 /execution-charset:utf-8"
                configure_cmd.append(f"-DCMAKE_C_FLAGS={utf8_flags}")
                configure_cmd.append(f"-DCMAKE_CXX_FLAGS={utf8_flags}")
                configure_cmd.append(f"-DCMAKE_C_FLAGS_RELEASE={utf8_flags}")
                configure_cmd.append(f"-DCMAKE_CXX_FLAGS_RELEASE={utf8_flags}")
            
            try:
                env = None
                if add_utf8_flag and os.name == "nt":
                    env = os.environ.copy()
                    existing_cl = env.get("CL", "")
                    if "/utf-8" not in existing_cl.lower():
                        env["CL"] = (existing_cl + f" {utf8_flags}").strip() if existing_cl else utf8_flags
                
                if not cache_path.exists():
                    configure_result = subprocess.run(
                        configure_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                        timeout=self.config.timeout.cmake_configure, env=env
                    )
                    if configure_result.returncode != 0:
                        combined = f"{configure_result.stderr}\n{configure_result.stdout}"
                        combined_lower = combined.lower()
                        needs_compiler = (
                            "no cmake_c_compiler could be found" in combined_lower
                            or "no cmake_cxx_compiler could be found" in combined_lower
                            or "the c compiler identification is unknown" in combined_lower
                            or "the cxx compiler identification is unknown" in combined_lower
                        )
                        if os.name == "nt" and needs_compiler:
                            fallback_cxx = configured_gcc_path if configured_gcc_path else cxx
                            fallback_cc = None
                            try:
                                cxx_path = Path(fallback_cxx)
                                cxx_ok = cxx_path.exists() if (cxx_path.is_absolute() or (("\\" in fallback_cxx) or ("/" in fallback_cxx))) else (shutil.which(fallback_cxx) is not None)
                            except Exception:
                                cxx_ok = False
                            
                            if not cxx_ok:
                                return False, (
                                    "CMake配置失败: 未找到可用的 C/C++ 编译器。\n"
                                    "当前环境下 CMake 也无法自动定位 MSVC（通常是未安装 VS 的 C++ 工作负载）。\n\n"
                                    f"{combined}"
                                )
                            
                            try:
                                cxx_path = Path(fallback_cxx)
                                if cxx_path.is_absolute() and cxx_path.exists():
                                    lower_name = cxx_path.name.lower()
                                    if lower_name in ("g++.exe", "g++"):
                                        gcc_name = "gcc.exe" if lower_name.endswith(".exe") else "gcc"
                                        gcc_path = cxx_path.with_name(gcc_name)
                                        if gcc_path.exists():
                                            fallback_cc = str(gcc_path)
                            except Exception:
                                fallback_cc = None
                            
                            if fallback_cc is None and str(fallback_cxx).lower() in ("g++", "g++.exe"):
                                fallback_cc = "gcc"
                            
                            retry_generator = None
                            if shutil.which("ninja") is not None:
                                retry_generator = "Ninja"
                            elif shutil.which("mingw32-make") is not None or shutil.which("make") is not None:
                                retry_generator = "MinGW Makefiles"
                            
                            if retry_generator is None:
                                return False, (
                                    "CMake配置失败: 未找到可用的 C/C++ 编译器（MSVC 未就绪），且未找到可用的构建工具（ninja/make）。\n"
                                    "请安装 Visual Studio 的 “使用 C++ 的桌面开发” 工作负载，或安装 Ninja/MinGW 并确保 g++ 在 PATH。\n\n"
                                    f"{combined}"
                                )
                            
                            try:
                                if build_dir.exists():
                                    shutil.rmtree(build_dir)
                            except Exception:
                                pass
                            build_dir.mkdir(parents=True, exist_ok=True)
                            cache_path = build_dir / "CMakeCache.txt"
                            
                            retry_configure_cmd = [
                                cmake,
                                "-G", retry_generator,
                                "-S", str(cmake_lists.parent),
                                "-B", str(build_dir),
                                "-DCMAKE_BUILD_TYPE=Release",
                                f"-DCMAKE_CXX_COMPILER={fallback_cxx}",
                            ]
                            if fallback_cc:
                                retry_configure_cmd.append(f"-DCMAKE_C_COMPILER={fallback_cc}")
                            
                            retry_configure = subprocess.run(
                                retry_configure_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=self.config.timeout.cmake_configure
                            )
                            if retry_configure.returncode != 0:
                                return False, f"CMake配置失败:\n{retry_configure.stderr}\n{retry_configure.stdout}"
                            
                        else:
                            return False, f"CMake配置失败:\n{combined}"
                
                build_cmd = [cmake, "--build", str(build_dir), "--config", "Release"]
                try:
                    parallel = int(getattr(self.config.parallel, "max_workers", 0) or 0)
                except Exception:
                    parallel = 0
                if parallel > 1:
                    build_cmd += ["--parallel", str(parallel)]
                build_result = subprocess.run(
                    build_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=self.config.timeout.cmake_build, env=env
                )
                if build_result.returncode != 0:
                    return False, f"CMake构建失败:\n{build_result.stderr}\n{build_result.stdout}"
                
                candidates = [
                    p for p in build_dir.rglob("*")
                    if p.is_file()
                    and "CMakeFiles" not in p.parts
                    and p.name.lower() in ("compiler", "compiler.exe")
                ]
                if not candidates and os.name != "nt":
                    candidates = [
                        p for p in build_dir.rglob("*")
                        if p.is_file() and "CMakeFiles" not in p.parts and os.access(p, os.X_OK)
                    ]
                if not candidates:
                    return False, f"CMake构建完成但未找到可执行文件: {build_dir}"

                def score(p: Path) -> Tuple[int, float]:
                    preferred = 1 if p.name.lower() in ("compiler", "compiler.exe") else 0
                    try:
                        mtime = p.stat().st_mtime
                    except OSError:
                        mtime = 0.0
                    return preferred, mtime

                chosen = max(candidates, key=score)
                shutil.copy2(chosen, self.compiler_exe)
                if os.name != "nt":
                    try:
                        self.compiler_exe.chmod(self.compiler_exe.stat().st_mode | 0o111)
                    except Exception:
                        pass
                return True, f"[{lang.upper()}] CMake构建成功 -> {chosen.name}"
            
            except subprocess.TimeoutExpired:
                return False, "编译超时"
            except FileNotFoundError as e:
                missing = e.filename if e.filename else cmake
                return False, f"找不到命令: {missing}，请确保已安装CMake并配置PATH或在config.yaml中指定路径"
            except Exception as e:
                return False, str(e)
        
        ext = ".c" if lang == "c" else ".cpp"
        source_files = list(self.project_src_dir.rglob(f"*{ext}"))
        
        # 如果是cpp也包含.c文件
        if lang == "cpp":
            source_files.extend(self.project_src_dir.rglob("*.c"))
        
        if not source_files:
            return False, f"找不到{lang.upper()}源文件"
        
        gcc = tools.get_gcc()
        
        try:
            # 编译
            cmd = [gcc, "-o", str(self.compiler_exe)] + [str(f) for f in source_files]
            if lang == "cpp":
                cmd.insert(1, "-std=c++17")
            
            result = subprocess.run(
                cmd, capture_output=True, text=True, errors="replace",
                timeout=self.config.timeout.gcc_compile
            )
            if result.returncode != 0:
                return False, f"编译失败:\n{result.stderr}"
            
            if os.name != "nt":
                try:
                    self.compiler_exe.chmod(self.compiler_exe.stat().st_mode | 0o111)
                except Exception:
                    pass
            return True, f"[{lang.upper()}] 成功编译 {len(source_files)} 个文件 -> {self.compiler_exe.name}"
        
        except subprocess.TimeoutExpired:
            return False, "编译超时"
        except FileNotFoundError as e:
            return False, f"找不到命令: {e.filename}，请确保已安装GCC并配置PATH或在config.yaml中指定路径"
        except Exception as e:
            return False, str(e)

    def _run_compiler(
        self, source_file: Path, worker_dir: Path, diagnostics_only: bool
    ) -> Tuple[bool, str]:
        """运行编译器，生成目标代码或错误诊断。"""
        testfile_path = worker_dir / "testfile.txt"
        diagnostics = worker_dir / "error.txt"
        artifacts = [worker_dir / name for names in OBJECT_CODE_FILES.values() for name in names]
        
        # 写入 testfile.txt
        content = read_file_safe(source_file)
        with open(testfile_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        
        for path in [diagnostics, *artifacts]:
            if path.exists():
                path.unlink()
        
        # 根据语言选择运行方式
        lang = self.compiler_config.language
        tools = self.config.tools
        
        if lang == "java":
            if not self.compiler_jar.exists():
                return False, "Compiler.jar不存在，请先编译项目"
            cmd = [tools.get_java()] + tools.get_java_options() + ["-jar", str(self.compiler_jar)]
        else:  # c/cpp
            if not self.compiler_exe.exists():
                return False, "Compiler.exe不存在，请先编译项目"
            cmd = [str(self.compiler_exe)]
        
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, errors="replace",
                timeout=self.config.timeout.compile, cwd=str(worker_dir)
            )
            if diagnostics_only and result.returncode >= 0 and (
                result.returncode == 0 or diagnostics.is_file()
            ):
                return True, ""
            if result.returncode != 0:
                return False, f"编译器错误:\n{result.stderr}\n{result.stdout}"
            if diagnostics.is_file() and read_file_safe(diagnostics).strip():
                return False, f"编译器报告错误:\n{read_file_safe(diagnostics)}"
            target_files = OBJECT_CODE_FILES.get(self.compiler_config.object_code, ())
            if not target_files:
                return False, f"不支持的目标代码: {self.compiler_config.object_code}"
            if not any((worker_dir / name).is_file() for name in target_files):
                return False, f"编译器未生成目标文件: {' / '.join(target_files)}"
            return True, ""
        except subprocess.TimeoutExpired:
            return False, "编译超时"
        except Exception as e:
            return False, str(e)

    def _read_instruction_statistics(self, worker_dir: Path) -> Tuple[Optional[float], Optional[str]]:
        """读取 MARS 2026 statistics.json 或旧版 InstructionStatistics.txt 并计算加权 cycle。"""
        json_stats_path = worker_dir / "statistics.json"
        if json_stats_path.is_file():
            try:
                data = json.loads(read_file_safe(json_stats_path))
                final_cycles = data.get("finalCycles")
                items = data.get("items") or {}
                parts = []
                for key in ("Divide", "Multiply", "Jump", "Branch", "Memory", "Other"):
                    if key in items and isinstance(items[key], dict):
                        cnt = items[key].get("instructionCount")
                        if cnt is not None:
                            parts.append(f"{key}={cnt}")
                breakdown = ", ".join(parts) if parts else None
                return (float(final_cycles) if final_cycles is not None else None), breakdown
            except Exception:
                pass

        stats_path = worker_dir / "InstructionStatistics.txt"
        if not stats_path.exists():
            return None, None

        counts = {}
        for raw in read_file_safe(stats_path).splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith("Final Cycle"):
                continue
            if ":" not in line:
                continue
            prefix, count_str = line.split(":", 1)
            name = prefix.split("(", 1)[0].strip()
            try:
                counts[name] = int(count_str.strip())
            except ValueError:
                continue

        # 从配置读取权重
        weights = self.config.instruction_weights
        
        final_cycle = 0.0
        for name, count in counts.items():
            weight = weights.get(name)
            if weight is None:
                continue
            final_cycle += count * weight

        parts = []
        for key in _CYCLE_BREAKDOWN_ORDER:
            if key in counts:
                parts.append(f"{key}={counts[key]}")
        for key in counts:
            if key not in _CYCLE_BREAKDOWN_ORDER:
                parts.append(f"{key}={counts[key]}")
        breakdown = ", ".join(parts) if parts else None

        return final_cycle, breakdown
     
    def _run_mars(
        self, input_file: Optional[Path], worker_dir: Path, exact_output: bool = False
    ) -> Tuple[Optional[str], str]:
        """运行Mars模拟器（自动适配 2026 BUAA MARS 4.6 与 2025 旧版 Mars.jar）"""
        mips_path = worker_dir / "mips.txt"
        tools = self.config.tools
        if self.is_mars_2026:
            cmd = [
                tools.get_java(),
                *tools.get_java_options(),
                "-jar", str(self.mars_jar),
                "--no-copyright",
                "--messages-to-stderr",
                "--assemble-error-exit-code=1",
                "--simulate-error-exit-code=2",
                "--instruction-statistics=statistics.json",
                str(mips_path),
            ]
            return self._run_target(cmd, input_file, worker_dir, self.config.timeout.mars, "Mars2026")

        cmd = [tools.get_java()] + tools.get_java_options() + ["-jar", str(self.mars_jar), "nc", str(mips_path)]
        if exact_output:
            cmd[-1:-1] = ["me", "ae1", "se1"]
            return self._run_target(cmd, input_file, worker_dir, self.config.timeout.mars, "Mars")
        
        input_data = ""
        if input_file and input_file.exists():
            input_data = read_file_safe(input_file)
        
        try:
            result = subprocess.run(
                cmd, input=input_data, capture_output=True, text=True, errors="replace",
                timeout=self.config.timeout.mars, cwd=str(worker_dir)
            )
            return result.stdout, ""
        except subprocess.TimeoutExpired:
            return None, "Mars执行超时"
        except Exception as e:
            return None, str(e)

    def _run_llvm(self, input_file: Optional[Path], worker_dir: Path) -> Tuple[Optional[str], str]:
        tools = self.config.tools
        runtime = Path(tools.llvm_runtime or "tools/libsysy.ll")
        if not runtime.is_absolute():
            runtime = self.test_dir / runtime
        if not runtime.is_file():
            return None, f"找不到 LLVM 运行时: {runtime}，请配置 tools.llvm_runtime"

        ir_file = next(
            worker_dir / name for name in OBJECT_CODE_FILES["llvm"] if (worker_dir / name).is_file()
        )
        executable = worker_dir / ("sysy_program.exe" if os.name == "nt" else "sysy_program")
        try:
            if ir_file.suffix == ".txt":
                ir_path = worker_dir / "sysy_program.ll"
                shutil.copyfile(ir_file, ir_path)
                ir_file = ir_path
            command = [tools.get_clang(), str(ir_file), str(runtime), "-o", str(executable)]
            result = subprocess.run(
                command, capture_output=True, text=True, errors="replace",
                timeout=self.config.timeout.gcc_compile, cwd=worker_dir,
            )
        except subprocess.TimeoutExpired:
            return None, "LLVM IR 编译和链接超时"
        except FileNotFoundError:
            return None, f"找不到 Clang: {tools.get_clang()}，请配置 tools.clang_path"
        except OSError as e:
            return None, str(e)
        if result.returncode != 0:
            return None, f"LLVM IR 编译和链接失败:\n{result.stderr or result.stdout}"
        return self._run_target(
            [str(executable)], input_file, worker_dir, self.config.timeout.gcc_run, "LLVM 程序"
        )

    @staticmethod
    def _run_target(
        command: List[str], input_file: Optional[Path], worker_dir: Path, timeout: int, label: str
    ) -> Tuple[Optional[str], str]:
        try:
            stdin = input_file.read_bytes() if input_file and input_file.is_file() else b""
            result = subprocess.run(
                command, input=stdin, capture_output=True, timeout=timeout, cwd=worker_dir,
            )
        except subprocess.TimeoutExpired:
            return None, f"{label} 执行超时"
        except OSError as e:
            return None, str(e)
        stdout = result.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n")
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace")
            return None, f"{label} 退出码 {result.returncode}:\n{stderr or stdout}"
        return stdout, ""
    
    def _run_gcc(
        self, source_file: Path, input_file: Optional[Path], worker_dir: Path, standard: str = "2025"
    ) -> Tuple[Optional[str], str]:
        """使用 gcc/g++ 编译运行获取期望结果（2026 模式自动链接 libsysy.c，使用 unsigned char）。"""
        tmp_src = worker_dir / "tmp_test.c"
        tmp_exe = worker_dir / ("tmp_test.exe" if os.name == "nt" else "tmp_test_bin")
        
        source_code = read_file_safe(source_file)
        tools = self.config.tools
        
        try:
            if standard == "2026":
                libsysy_c = Path(tools.libsysy_c or "tools/libsysy.c")
                if not libsysy_c.is_absolute():
                    libsysy_c = (self.test_dir / libsysy_c).resolve()
                if not libsysy_c.is_file():
                    return None, f"找不到 2026 运行时库: {libsysy_c}"
                libsysy_obj = self.work_dir / "libsysy_2026.o"
                if not libsysy_obj.is_file():
                    lib_res = subprocess.run(
                        ["gcc", "-x", "c", "-std=c11", "-funsigned-char", "-c",
                         f"-I{libsysy_c.parent}", str(libsysy_c), "-o", str(libsysy_obj)],
                        capture_output=True, text=True, errors="replace",
                        timeout=self.config.timeout.gcc_compile,
                    )
                    if lib_res.returncode != 0:
                        return None, f"libsysy.c 编译失败:\n{lib_res.stderr or lib_res.stdout}"
                # 使用 g++ 兼容 SysY 的 const int 数组长度与 {} 空初始化，同时链接官方 C 版 libsysy.o
                tmp_cpp = worker_dir / "tmp_test.cpp"
                full_code = 'extern "C" {\n#include "libsysy.h"\n}\n' + source_code
                with open(tmp_cpp, "w", encoding="utf-8", newline="\n") as f:
                    f.write(full_code)
                compile_cmd = [
                    tools.get_gcc(), "-std=c++17", "-funsigned-char", "-fno-operator-names",
                    "-fpermissive", "-Wno-narrowing", f"-I{libsysy_c.parent}",
                    str(tmp_cpp), str(libsysy_obj), "-o", str(tmp_exe),
                ]
                tmp_src = tmp_cpp
            else:
                full_code = self.config.c_header + source_code
                with open(tmp_src, "w", encoding="utf-8", newline="\n") as f:
                    f.write(full_code)
                compile_cmd = [tools.get_gcc(), str(tmp_src), "-o", str(tmp_exe)]
            
            compile_result = subprocess.run(
                compile_cmd,
                capture_output=True, text=True, errors="replace",
                timeout=self.config.timeout.gcc_compile
            )
            
            if compile_result.returncode != 0:
                error_msg = compile_result.stderr or compile_result.stdout or "(无错误信息)"
                return None, f"C参考编译失败:\n{error_msg}"
            
            return self._run_target(
                [str(tmp_exe)], input_file, worker_dir, self.config.timeout.gcc_run, "GCC 参考程序"
            )
            
        except subprocess.TimeoutExpired:
            return None, "gcc编译超时"
        except FileNotFoundError as e:
            return None, f"找不到 {e.filename}，请确保已安装或在config.yaml中配置路径"
        except Exception as e:
            return None, str(e)
        finally:
            for f in [tmp_src, tmp_exe]:
                if f.exists():
                    try:
                        f.unlink()
                    except Exception:
                        pass

    def is_compiler_ready(self) -> bool:
        """检查编译器是否已编译"""
        lang = self.compiler_config.language
        if lang == "java":
            return self.compiler_jar.exists()
        else:
            return self.compiler_exe.exists()

    def _is_compile_only_case(self, testfile: Path) -> bool:
        """若用例目录存在 compile_only 标记，则仅测试编译阶段（不运行 Mars / g++ 对拍）。"""
        case_dir = testfile.parent
        for flag in ("compile_only", "compile_only.txt", ".compile_only"):
            if (case_dir / flag).exists():
                return True
        return False

    def test(
        self,
        testfile: Path,
        input_file: Optional[Path] = None,
        expected_output_file: Optional[Path] = None,
        worker_id: int = 0,
        *,
        standard: Optional[str] = None,
    ) -> TestResult:
        """评测目标代码或诊断，2026 运行用例使用显式答案。"""
        if not testfile.exists():
            return TestResult(TestStatus.SKIPPED, f"找不到测试文件: {testfile}")
        
        # 检查编译器是否已编译
        if not self.is_compiler_ready():
            return TestResult(TestStatus.SKIPPED, "请先编译项目")
        
        if standard is None:
            suite_2026 = self.test_dir / "testcases" / SYSY_2026_SUITE
            standard = "2026" if suite_2026 in testfile.resolve().parents else "2025"
        exact_output = standard == "2026"
        error_answer = testfile.with_name("error.txt")
        diagnostics_only = error_answer.is_file()
        compile_only = self._is_compile_only_case(testfile)

        worker_dir = self._get_worker_dir(worker_id)
        
        # 1. 编译
        compile_start = time.monotonic()
        success, msg = self._run_compiler(testfile, worker_dir, diagnostics_only)
        compile_time_ms = int((time.monotonic() - compile_start) * 1000)
        if not success:
            return TestResult(TestStatus.COMPILE_ERROR, msg, compile_time_ms=compile_time_ms)

        if diagnostics_only:
            return self._check_diagnostics(error_answer, worker_dir, compile_time_ms)

        if compile_only:
            return TestResult(TestStatus.PASSED, "compile-only", compile_time_ms=compile_time_ms)

        # 清理旧的统计文件，避免误读上一次结果
        for stats_name in ("InstructionStatistics.txt", "statistics.json"):
            stats_path = worker_dir / stats_name
            if stats_path.exists():
                stats_path.unlink()
        
        # 2. 运行目标程序
        if self.compiler_config.object_code == "llvm":
            actual_output, runtime_error = self._run_llvm(input_file, worker_dir)
            cycle, cycle_breakdown = None, None
        else:
            actual_output, runtime_error = self._run_mars(input_file, worker_dir, exact_output)
            cycle, cycle_breakdown = self._read_instruction_statistics(worker_dir)
        if actual_output is None:
            return TestResult(
                TestStatus.RUNTIME_ERROR,
                runtime_error,
                compile_time_ms=compile_time_ms,
                cycle=cycle,
                cycle_breakdown=cycle_breakdown,
            )
        
        # 3. 获取期望结果（优先 ans.txt）
        expected_out: Optional[str] = None
        expected_err: str = ""
        if expected_output_file and expected_output_file.exists():
            if exact_output:
                try:
                    expected_out = expected_output_file.read_bytes().decode("utf-8").replace("\r\n", "\n")
                except (OSError, UnicodeError) as error:
                    return TestResult(TestStatus.SKIPPED, f"无法读取 UTF-8 答案: {error}")
            else:
                expected_out = read_file_safe(expected_output_file)
        else:
            expected_out, expected_err = self._run_gcc(testfile, input_file, worker_dir, standard=standard)

        if expected_out is None:
            return TestResult(
                TestStatus.SKIPPED,
                f"获取期望输出失败: {expected_err}",
                compile_time_ms=compile_time_ms,
                cycle=cycle,
                cycle_breakdown=cycle_breakdown,
            )
        
        # 4. 比较结果
        matches = actual_output == expected_out if exact_output else compare_outputs(actual_output, expected_out)
        if matches:
            return TestResult(
                TestStatus.PASSED,
                compile_time_ms=compile_time_ms,
                cycle=cycle,
                cycle_breakdown=cycle_breakdown,
            )
        else:
            return TestResult(
                TestStatus.FAILED, "输出不匹配",
                actual_output=actual_output, expected_output=expected_out,
                compile_time_ms=compile_time_ms,
                cycle=cycle,
                cycle_breakdown=cycle_breakdown,
                show_whitespace=exact_output,
            )

    @staticmethod
    def _check_diagnostics(expected_file: Path, worker_dir: Path, compile_time_ms: int) -> TestResult:
        expected = read_file_safe(expected_file)
        actual_file = worker_dir / "error.txt"
        actual = read_file_safe(actual_file) if actual_file.is_file() else ""
        outputs = {
            "actual_output": actual,
            "expected_output": expected,
            "compile_time_ms": compile_time_ms,
            "show_whitespace": True,
        }
        if not expected.strip():
            return TestResult(TestStatus.SKIPPED, "用例的 error.txt 没有预期诊断", **outputs)
        if not actual_file.is_file():
            return TestResult(TestStatus.FAILED, "编译器未生成 error.txt", **outputs)
        for names in OBJECT_CODE_FILES.values():
            if any((worker_dir / name).is_file() and (worker_dir / name).stat().st_size for name in names):
                return TestResult(TestStatus.FAILED, "错误用例生成了目标代码", **outputs)
        if actual.splitlines() != expected.splitlines():
            return TestResult(TestStatus.FAILED, "错误行号或类别码不匹配", **outputs)
        return TestResult(TestStatus.PASSED, "错误诊断匹配", compile_time_ms=compile_time_ms)
    
    def test_parallel(
        self,
        cases: List[TestCase],
        max_workers: int = 4,
        callback=None,
        ramp_up_time: float = 5.0,
        ramp_up_threshold: int = 64
    ) -> List[Tuple[TestCase, TestResult]]:
        """
        并行测试多个用例
        
        Args:
            cases: 测试用例列表
            max_workers: 最大并行数
            callback: 回调函数 callback(case, result, progress)
            ramp_up_time: 渐进启动总时间（秒）
            ramp_up_threshold: 测试用例数量阈值，低于此值立即全部启动
        
        Returns:
            [(case, result), ...]
        """
        import time
        
        if not self.is_compiler_ready():
            return [(c, TestResult(TestStatus.SKIPPED, "请先编译项目")) for c in cases]
        
        results = []
        total = len(cases)
        completed = 0
        lock = threading.Lock()
        
        def run_test(task: TestTask) -> Tuple[TestCase, TestResult]:
            # worker_id 由线程动态分配，确保每个线程有独立工作目录
            worker_id = self._get_thread_worker_id(max_workers)
            result = self.test(
                task.case.testfile,
                task.case.input_file,
                task.case.expected_output_file,
                worker_id,
            )
            return task.case, result
        
        tasks = [TestTask(case) for case in cases]
        
        # 决定是否渐进启动
        use_ramp_up = total >= ramp_up_threshold
        
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {}
            
            if use_ramp_up:
                # 渐进式启动：在 ramp_up_time 秒内均匀提交所有任务
                interval = ramp_up_time / total if total > 0 else 0
                for i, task in enumerate(tasks):
                    futures[executor.submit(run_test, task)] = task
                    if i < total - 1:  # 最后一个不需要等待
                        time.sleep(interval)
            else:
                # 立即全部启动
                futures = {executor.submit(run_test, task): task for task in tasks}
            
            for future in as_completed(futures):
                case, result = future.result()
                with lock:
                    results.append((case, result))
                    completed += 1
                
                if callback:
                    callback(case, result, completed / total * 100)
        
        return results
    
    def cleanup_workers(self):
        """清理所有工作目录"""
        if self.work_dir.exists():
            for item in self.work_dir.iterdir():
                if item.is_dir() and item.name.startswith("worker_"):
                    try:
                        shutil.rmtree(item)
                    except:
                        pass
