"""AI 生成用例的本地工具。"""
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional

from ..discovery import SYSY_2026_SUITE
from ..tester import CompilerTester


@dataclass
class ToolResult:
    success: bool
    message: str


class SysYToolServer:
    def __init__(self, tester: CompilerTester, standard: str):
        self.tester = tester
        self.standard = standard
        self.source = ""
        self.stdin = ""
        self.answer = ""
        self.validated = False

    def get_tools_schema(self) -> list:
        content = {"content": {"type": "string"}}
        tools = [
            ("generate_testfile", "设置 SysY 源码", content),
            ("generate_input", "设置原样传给程序的输入，无输入时传空字符串", content),
            ("run_compiler", "用所选编译器验证预先推导出的标准输出", {
                "expected_output": {"type": "string", "description": "预期标准输出，保留所有空白和换行"},
            }),
            ("save_testcase", "保存已经通过验证的用例", {
                "lib_name": {"type": "string", "description": "当前文法版本下的测试库名称"},
                "test_number": {"type": "integer", "minimum": 1},
            }),
            ("discard_case", "放弃当前用例", {"reason": {"type": "string"}}),
        ]
        return [
            {
                "name": name,
                "description": description,
                "input_schema": {
                    "type": "object",
                    "properties": properties,
                    "required": list(properties),
                },
            }
            for name, description, properties in tools
        ]

    def call_tool(self, name: str, arguments: dict) -> ToolResult:
        if name == "generate_testfile":
            content = arguments.get("content", "")
            if not content.strip():
                return ToolResult(False, "源代码内容不能为空")
            self.source = content
            self.validated = False
            return ToolResult(True, "已更新源码")
        if name == "generate_input":
            self.stdin = arguments.get("content", "")
            self.validated = False
            return ToolResult(True, "已更新输入")
        if name == "run_compiler":
            return self._run_compiler(arguments.get("expected_output"))
        if name == "save_testcase":
            return self._save_testcase(arguments.get("lib_name", ""), arguments.get("test_number"))
        if name == "discard_case":
            self.source = self.stdin = self.answer = ""
            self.validated = False
            return ToolResult(True, "已放弃当前用例")
        return ToolResult(False, f"未知工具: {name}")

    def _write_case(self, directory: Path) -> None:
        for filename, content in (("testfile.txt", self.source), ("in.txt", self.stdin), ("ans.txt", self.answer)):
            (directory / filename).write_bytes(content.encode("utf-8"))

    def _run_compiler(self, expected_output: Optional[str]) -> ToolResult:
        self.validated = False
        if not self.source:
            return ToolResult(False, "请先生成源码")
        if not isinstance(expected_output, str):
            return ToolResult(False, "请提供预期标准输出")
        self.answer = expected_output
        with TemporaryDirectory(dir=self.tester.work_dir) as tmp:
            case_dir = Path(tmp)
            self._write_case(case_dir)
            result = self.tester.test(
                case_dir / "testfile.txt", case_dir / "in.txt", case_dir / "ans.txt",
                worker_id=-1, standard=self.standard,
            )

        self.validated = result.passed
        if result.passed:
            return ToolResult(True, "编译运行成功，输出匹配")
        message = f"{result.status.value} {result.message}".strip()
        if result.actual_output is not None:
            message += f"\n实际输出 {result.actual_output!r}\n期望输出 {result.expected_output!r}"
        return ToolResult(False, message)

    def _save_testcase(self, lib_name: str, test_number: int) -> ToolResult:
        if not self.validated:
            return ToolResult(False, "请先验证当前源码、输入和预期输出")
        if not lib_name.strip() or not isinstance(test_number, int) or test_number < 1:
            return ToolResult(False, "请输入测试库名称与正整数编号")

        root = self.tester.test_dir / "testcases"
        if self.standard == "2026":
            root /= SYSY_2026_SUITE
        case_dir = (root / lib_name / f"testcase{test_number}").resolve()
        if root not in case_dir.parents or (
            self.standard == "2025" and root / SYSY_2026_SUITE in case_dir.parents
        ):
            return ToolResult(False, "测试库必须位于当前文法版本的目录中")
        if case_dir.exists():
            return ToolResult(False, f"用例已存在: {case_dir.relative_to(root)}")

        case_dir.mkdir(parents=True)
        self._write_case(case_dir)
        self.source = self.stdin = self.answer = ""
        self.validated = False
        return ToolResult(True, f"已保存 {case_dir.relative_to(self.tester.test_dir)}")
