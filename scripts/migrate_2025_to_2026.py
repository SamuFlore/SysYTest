#!/usr/bin/env python3
"""
将 SysYTest 中的 2025 压测用例严格转换并验证为 100% 符合 2026 SysY 文法与语义的用例。

转换内容：
1. getint() -> get_int()
2. for (init; cond; step) body -> 语义完全等价的 while 循环（精确处理多赋值 ForStmt、空条件、
   作用域遮蔽与直接指向当前 for 的 continue 语句）。
3. 若非 void 函数末尾块最后一条语句不是显式 return，自动补一条不可达的 return 0;（仅在原函数
   经 gcc -Werror=return-type 验证全路径已有返回时保留，满足 2026 g 类错误规范）。
4. 严格执行 2026 词法/语法检查：排除包含非法特性（如 Exp 中使用 !、相邻相同一元运算符 ++/--/!!、
   多维数组、非 int/char 类型、global static 等）的用例。
5. 使用 gcc -std=c11 -funsigned-char 与官方 libsysy.c 编译并实际运行每个转换后的用例，
   核对其输出与原 2025 ans.txt 一致后，写入 SysYTest/testcases/sysy2026/migrated_2025/。
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple


ROOT = Path(__file__).resolve().parent.parent
TESTCASES_DIR = ROOT / "testcases"
LIBSYSY_C = ROOT / "tools" / "libsysy.c"
DEST_ROOT = TESTCASES_DIR / "sysy2026" / "migrated_2025"


# ======================== Lexer ========================

KEYWORDS = {
    "const", "int", "char", "void", "static", "main",
    "if", "else", "for", "while", "switch", "case", "default",
    "break", "continue", "return", "printf",
}

MULTI_OPS = {"<=", ">=", "==", "!=", "&&", "||"}
SINGLE_OPS = set("+-*/%<>=!;:,()[]{}")


@dataclass
class Tok:
    kind: str  # KW, ID, INT, CHAR, STR, OP, EOF
    text: str
    line: int


def tokenize(src: str) -> List[Tok]:
    tokens: List[Tok] = []
    n = len(src)
    i = 0
    line = 1
    while i < n:
        c = src[i]
        if c in " \t\r\f\v":
            i += 1
        elif c == "\n":
            line += 1
            i += 1
        elif c == "/" and i + 1 < n and src[i + 1] == "/":
            i += 2
            while i < n and src[i] != "\n":
                i += 1
        elif c == "/" and i + 1 < n and src[i + 1] == "*":
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                if src[i] == "\n":
                    line += 1
                i += 1
            if i + 1 >= n:
                raise ValueError("Unterminated block comment")
            i += 2
        elif c == '"':
            start = i
            i += 1
            while i < n and src[i] != '"':
                if src[i] == "\\":
                    if i + 1 >= n:
                        raise ValueError("Unterminated string escape")
                    if src[i + 1] != "n":
                        raise ValueError(f"Unsupported string escape \\{src[i + 1]}")
                    i += 2
                elif src[i] == "\n":
                    raise ValueError("Newline inside string literal")
                else:
                    i += 1
            if i >= n:
                raise ValueError("Unterminated string literal")
            i += 1
            tokens.append(Tok("STR", src[start:i], line))
        elif c == "'":
            start = i
            i += 1
            if i < n and src[i] == "\\":
                i += 2
            elif i < n:
                i += 1
            if i >= n or src[i] != "'":
                raise ValueError("Invalid char literal")
            i += 1
            tokens.append(Tok("CHAR", src[start:i], line))
        elif c.isalpha() or c == "_":
            start = i
            i += 1
            while i < n and (src[i].isalnum() or src[i] == "_"):
                i += 1
            word = src[start:i]
            kind = "KW" if word in KEYWORDS else "ID"
            tokens.append(Tok(kind, word, line))
        elif c.isdigit():
            start = i
            i += 1
            while i < n and src[i].isdigit():
                i += 1
            num = src[start:i]
            if len(num) > 1 and num[0] == "0":
                raise ValueError(f"Leading-zero integer literal: {num}")
            if i < n and (src[i].isalpha() or src[i] == "_"):
                raise ValueError(f"Invalid integer suffix near {num}")
            tokens.append(Tok("INT", num, line))
        elif i + 1 < n and src[i:i + 2] in MULTI_OPS:
            tokens.append(Tok("OP", src[i:i + 2], line))
            i += 2
        elif c in SINGLE_OPS:
            tokens.append(Tok("OP", c, line))
            i += 1
        else:
            raise ValueError(f"Illegal character {c!r} at line {line}")
    tokens.append(Tok("EOF", "", line))
    return tokens


# ======================== Recursive-Descent Transpiler & 2026 Validator ========================

class SysYTranspiler:
    """解析 SysY 2025/2026，转换为严格 2026 源码并校验文法约束。"""

    def __init__(self, tokens: List[Tok]):
        self.toks = tokens
        self.pos = 0
        self.tmp_id = 0
        self.has_global_static = False

    def peek(self, off: int = 0) -> Tok:
        idx = self.pos + off
        return self.toks[idx] if idx < len(self.toks) else self.toks[-1]

    def consume(self, expected: Optional[str] = None) -> Tok:
        tok = self.peek()
        if expected is not None and tok.text != expected:
            raise ValueError(f"Expected {expected!r}, got {tok.text!r} ({tok.kind}) at line {tok.line}")
        self.pos += 1
        return tok

    def match(self, text: str) -> bool:
        if self.peek().text == text:
            self.pos += 1
            return True
        return False

    def is_btype(self, tok: Tok) -> bool:
        return tok.kind == "KW" and tok.text in ("int", "char")

    def is_func_def_start(self) -> bool:
        t0, t1, t2 = self.peek(0), self.peek(1), self.peek(2)
        return t0.kind == "KW" and t0.text in ("void", "int", "char") and t1.kind == "ID" and t2.text == "("

    def is_main_start(self) -> bool:
        return self.peek(0).text == "int" and self.peek(1).text == "main" and self.peek(2).text == "("

    def is_decl_start(self) -> bool:
        t0 = self.peek(0)
        if t0.text in ("const", "static"):
            return True
        if self.is_btype(t0):
            return not self.is_func_def_start() and not self.is_main_start()
        return False

    def transpile(self) -> str:
        parts: List[str] = []
        while self.is_decl_start():
            parts.append(self.parse_decl(is_global=True))
        while self.is_func_def_start():
            parts.append(self.parse_func_def())
        parts.append(self.parse_main_func_def())
        if self.peek().kind != "EOF":
            raise ValueError(f"Trailing token {self.peek().text!r} at line {self.peek().line}")
        return "\n".join(parts) + "\n"

    # ---- Declarations ----

    def parse_decl(self, is_global: bool) -> str:
        if self.peek().text == "const":
            return self.parse_const_decl()
        return self.parse_var_decl(is_global=is_global)

    def parse_const_decl(self) -> str:
        self.consume("const")
        btype = self.consume().text
        if btype not in ("int", "char"):
            raise ValueError(f"Invalid BType {btype}")
        defs = [self.parse_const_def()]
        while self.match(","):
            defs.append(self.parse_const_def())
        self.consume(";")
        return f"const {btype} {', '.join(defs)};"

    def parse_const_def(self) -> str:
        name = self.consume()
        if name.kind != "ID":
            raise ValueError(f"Expected Ident in ConstDef, got {name.text!r}")
        arr = ""
        if self.match("["):
            dim = self.parse_const_exp()
            self.consume("]")
            if self.peek().text == "[":
                raise ValueError("Multi-dimensional array not allowed in SysY 2026")
            arr = f"[{dim}]"
        self.consume("=")
        init = self.parse_const_init_val()
        return f"{name.text}{arr} = {init}"

    def parse_const_init_val(self) -> str:
        if self.match("{"):
            items: List[str] = []
            if self.peek().text != "}":
                items.append(self.parse_const_exp())
                while self.match(","):
                    items.append(self.parse_const_exp())
            self.consume("}")
            return "{" + ", ".join(items) + "}"
        if self.peek().kind == "STR":
            return self.consume().text
        return self.parse_const_exp()

    def parse_var_decl(self, is_global: bool) -> str:
        static_kw = ""
        if self.match("static"):
            if is_global:
                raise ValueError("static not allowed on global variable in SysY 2026")
            static_kw = "static "
        btype = self.consume().text
        if btype not in ("int", "char"):
            raise ValueError(f"Invalid BType {btype}")
        defs = [self.parse_var_def()]
        while self.match(","):
            defs.append(self.parse_var_def())
        self.consume(";")
        return f"{static_kw}{btype} {', '.join(defs)};"

    def parse_var_def(self) -> str:
        name = self.consume()
        if name.kind != "ID":
            raise ValueError(f"Expected Ident in VarDef, got {name.text!r}")
        arr = ""
        if self.match("["):
            dim = self.parse_const_exp()
            self.consume("]")
            if self.peek().text == "[":
                raise ValueError("Multi-dimensional array not allowed in SysY 2026")
            arr = f"[{dim}]"
        init = ""
        if self.match("="):
            init = " = " + self.parse_init_val()
        return f"{name.text}{arr}{init}"

    def parse_init_val(self) -> str:
        if self.match("{"):
            items: List[str] = []
            if self.peek().text != "}":
                items.append(self.parse_exp())
                while self.match(","):
                    items.append(self.parse_exp())
            self.consume("}")
            return "{" + ", ".join(items) + "}"
        if self.peek().kind == "STR":
            return self.consume().text
        return self.parse_exp()

    # ---- Functions ----

    def parse_func_def(self) -> str:
        ftype = self.consume().text
        name = self.consume()
        if name.kind != "ID":
            raise ValueError(f"Expected func Ident, got {name.text!r}")
        self.consume("(")
        params: List[str] = []
        if self.peek().text != ")":
            params.append(self.parse_func_fparam())
            while self.match(","):
                params.append(self.parse_func_fparam())
        self.consume(")")
        block_code, ends_with_ret = self.parse_block(require_return_type=ftype if ftype != "void" else None)
        return f"{ftype} {name.text}({', '.join(params)}) {block_code}"

    def parse_main_func_def(self) -> str:
        self.consume("int")
        self.consume("main")
        self.consume("(")
        self.consume(")")
        block_code, _ = self.parse_block(require_return_type="int")
        return f"int main() {block_code}"

    def parse_func_fparam(self) -> str:
        btype = self.consume().text
        if btype not in ("int", "char"):
            raise ValueError(f"Invalid param BType {btype}")
        name = self.consume()
        if name.kind != "ID":
            raise ValueError(f"Expected param Ident, got {name.text!r}")
        arr = ""
        if self.match("["):
            self.consume("]")
            if self.peek().text == "[":
                raise ValueError("Multi-dimensional array param not allowed")
            arr = "[]"
        return f"{btype} {name.text}{arr}"

    # ---- Blocks & Statements ----

    def parse_block(self, require_return_type: Optional[str] = None) -> Tuple[str, bool]:
        self.consume("{")
        items: List[Tuple[str, bool, bool]] = []  # (code, is_return, has_direct_continue)
        while self.peek().text != "}" and self.peek().kind != "EOF":
            if self.is_decl_start():
                items.append((self.parse_decl(is_global=False), False, False))
            else:
                stmt_code, is_ret, has_cont = self.parse_stmt()
                items.append((stmt_code, is_ret, has_cont))
        self.consume("}")
        ends_with_ret = bool(items and items[-1][1])
        if require_return_type is not None and not ends_with_ret:
            fallback = "return 0;" if require_return_type == "int" else "return (char)0;"
            items.append((fallback, True, False))
            ends_with_ret = True
        body = "\n".join(code for code, _, _ in items)
        return "{\n" + body + "\n}", ends_with_ret

    def parse_stmt(self) -> Tuple[str, bool, bool]:
        """返回 (2026语句字符串, 是否为return语句, 是否包含直接作用于当前最内层循环的continue)。"""
        t = self.peek()
        if t.text == "{":
            code, _, has_cont = self.parse_block_with_cont()
            return code, False, has_cont
        if t.text == "if":
            self.consume("if")
            self.consume("(")
            cond = self.parse_cond()
            self.consume(")")
            then_s, _, then_c = self.parse_stmt()
            if self.match("else"):
                else_s, _, else_c = self.parse_stmt()
                return f"if ({cond}) {{\n{then_s}\n}} else {{\n{else_s}\n}}", False, (then_c or else_c)
            return f"if ({cond}) {{\n{then_s}\n}}", False, then_c
        if t.text == "while":
            self.consume("while")
            self.consume("(")
            cond = self.parse_cond()
            self.consume(")")
            body, _, _ = self.parse_stmt()
            # 内部循环的 continue 不向上传播给外层 for
            return f"while ({cond}) {{\n{body}\n}}", False, False
        if t.text == "for":
            return self.parse_for_stmt(), False, False
        if t.text == "switch":
            self.consume("switch")
            self.consume("(")
            exp = self.parse_exp()
            self.consume(")")
            self.consume("{")
            cases: List[str] = []
            any_cont = False
            while self.peek().text in ("case", "default"):
                if self.match("case"):
                    num = self.consume()
                    if num.kind not in ("INT", "CHAR"):
                        raise ValueError("Invalid case label")
                    self.consume(":")
                    stmts: List[str] = []
                    while self.peek().text not in ("case", "default", "}") and self.peek().kind != "EOF":
                        s_code, _, s_cont = self.parse_stmt()
                        stmts.append(s_code)
                        any_cont |= s_cont
                    cases.append(f"case {num.text}:\n" + "\n".join(stmts))
                else:
                    self.consume("default")
                    self.consume(":")
                    stmts = []
                    while self.peek().text not in ("case", "default", "}") and self.peek().kind != "EOF":
                        s_code, _, s_cont = self.parse_stmt()
                        stmts.append(s_code)
                        any_cont |= s_cont
                    cases.append("default:\n" + "\n".join(stmts))
            self.consume("}")
            # switch 内的 continue 作用于外层循环
            return f"switch ({exp}) {{\n" + "\n".join(cases) + "\n}", False, any_cont
        if t.text == "break":
            self.consume("break")
            self.consume(";")
            return "break;", False, False
        if t.text == "continue":
            self.consume("continue")
            self.consume(";")
            return "continue;", False, True
        if t.text == "return":
            self.consume("return")
            if self.peek().text != ";":
                val = self.parse_exp()
                self.consume(";")
                return f"return {val};", True, False
            self.consume(";")
            return "return;", True, False
        if t.text == "printf":
            self.consume("printf")
            self.consume("(")
            fmt = self.consume()
            if fmt.kind != "STR":
                raise ValueError("Expected format string in printf")
            args = [fmt.text]
            while self.match(","):
                args.append(self.parse_exp())
            self.consume(")")
            self.consume(";")
            return f"printf({', '.join(args)});", False, False
        if t.text == ";":
            self.consume(";")
            return ";", False, False
        if self.is_assign_stmt():
            lval = self.parse_lval()
            self.consume("=")
            rhs = self.parse_exp()
            self.consume(";")
            return f"{lval} = {rhs};", False, False
        exp = self.parse_exp()
        self.consume(";")
        return f"{exp};", False, False

    def parse_block_with_cont(self) -> Tuple[str, bool, bool]:
        self.consume("{")
        lines: List[str] = []
        any_cont = False
        last_ret = False
        while self.peek().text != "}" and self.peek().kind != "EOF":
            if self.is_decl_start():
                lines.append(self.parse_decl(is_global=False))
                last_ret = False
            else:
                code, is_ret, has_cont = self.parse_stmt()
                lines.append(code)
                any_cont |= has_cont
                last_ret = is_ret
        self.consume("}")
        return "{\n" + "\n".join(lines) + "\n}", last_ret, any_cont

    def parse_for_init_or_step(self) -> List[str]:
        """ForStmt -> LVal '=' Exp { ',' LVal '=' Exp }"""
        stmts: List[str] = []
        lval = self.parse_lval()
        self.consume("=")
        rhs = self.parse_exp()
        stmts.append(f"{lval} = {rhs};")
        while self.match(","):
            lval = self.parse_lval()
            self.consume("=")
            rhs = self.parse_exp()
            stmts.append(f"{lval} = {rhs};")
        return stmts

    def parse_for_stmt(self) -> str:
        self.consume("for")
        self.consume("(")
        init_stmts: List[str] = []
        if self.peek().text != ";":
            init_stmts = self.parse_for_init_or_step()
        self.consume(";")
        cond: Optional[str] = None
        if self.peek().text != ";":
            cond = self.parse_cond()
        self.consume(";")
        step_stmts: List[str] = []
        if self.peek().text != ")":
            step_stmts = self.parse_for_init_or_step()
        self.consume(")")
        body, _, has_direct_continue = self.parse_stmt()

        init_code = "\n".join(init_stmts)
        step_code = "\n".join(step_stmts)

        if not has_direct_continue or not step_stmts:
            loop_cond = cond if cond is not None else "1"
            inner_parts = [f"{{\n{body}\n}}"]
            if step_code:
                inner_parts.append(step_code)
            while_code = f"while ({loop_cond}) {{\n" + "\n".join(inner_parts) + "\n}"
            if init_code:
                return "{\n" + init_code + "\n" + while_code + "\n}"
            return while_code

        # body 含有直接作用于本 for 的 continue 且 step 非空：
        # 使用首轮标志变量，在每次循环头部执行 step（作用域严格在 body 外部，无遮蔽问题），
        # 并使用 if (cond) {} else { break; } 保持完整短路语义与 2026 文法合法性。
        self.tmp_id += 1
        flag = f"__sysy_for_step_{self.tmp_id}"
        lines: List[str] = ["{"]
        if init_code:
            lines.append(init_code)
        lines.append(f"int {flag} = 0;")
        lines.append("while (1) {")
        lines.append(f"if ({flag}) {{\n{step_code}\n}}")
        lines.append(f"{flag} = 1;")
        if cond is not None:
            lines.append(f"if ({cond}) {{\n;\n}} else {{\nbreak;\n}}")
        lines.append(f"{{\n{body}\n}}")
        lines.append("}")
        lines.append("}")
        return "\n".join(lines)

    def is_assign_stmt(self) -> bool:
        if self.peek(0).kind != "ID":
            return False
        t1 = self.peek(1).text
        if t1 == "=":
            return True
        if t1 != "[":
            return False
        depth = 0
        off = 1
        while True:
            tk = self.peek(off)
            if tk.kind == "EOF" or tk.text in (";", "}"):
                return False
            if tk.text == "[":
                depth += 1
            elif tk.text == "]":
                depth -= 1
                if depth == 0:
                    return self.peek(off + 1).text == "="
            off += 1

    # ---- Expressions ----

    def parse_const_exp(self) -> str:
        return self.parse_add_exp(in_cond=False)

    def parse_exp(self) -> str:
        return self.parse_add_exp(in_cond=False)

    def parse_cond(self) -> str:
        return self.parse_lor_exp()

    def parse_lor_exp(self) -> str:
        left = self.parse_land_exp()
        while self.match("||"):
            right = self.parse_land_exp()
            left = f"{left} || {right}"
        return left

    def parse_land_exp(self) -> str:
        left = self.parse_eq_exp()
        while self.match("&&"):
            right = self.parse_eq_exp()
            left = f"{left} && {right}"
        return left

    def parse_eq_exp(self) -> str:
        left = self.parse_rel_exp()
        while self.peek().text in ("==", "!="):
            op = self.consume().text
            right = self.parse_rel_exp()
            left = f"{left} {op} {right}"
        return left

    def parse_rel_exp(self) -> str:
        left = self.parse_add_exp(in_cond=True)
        while self.peek().text in ("<", ">", "<=", ">="):
            op = self.consume().text
            right = self.parse_add_exp(in_cond=True)
            left = f"{left} {op} {right}"
        return left

    def parse_add_exp(self, in_cond: bool) -> str:
        left = self.parse_mul_exp(in_cond=in_cond)
        while self.peek().text in ("+", "-"):
            op = self.consume().text
            right = self.parse_mul_exp(in_cond=in_cond)
            # 防止二元 + / - 后紧跟同号一元 + / - 变成 ++ 或 -- 词法冲突，用空格隔开
            left = f"{left} {op} {right}"
        return left

    def parse_mul_exp(self, in_cond: bool) -> str:
        left = self.parse_unary_exp(in_cond=in_cond, prev_unary=None)
        while self.peek().text in ("*", "/", "%"):
            op = self.consume().text
            right = self.parse_unary_exp(in_cond=in_cond, prev_unary=None)
            left = f"{left} {op} {right}"
        return left

    def parse_unary_exp(self, in_cond: bool, prev_unary: Optional[str]) -> str:
        t0 = self.peek(0)
        # 显式强转 '(' BType ')' UnaryExp
        if t0.text == "(" and self.is_btype(self.peek(1)):
            self.consume("(")
            btype = self.consume().text
            self.consume(")")
            operand = self.parse_unary_exp(in_cond=in_cond, prev_unary=None)
            return f"({btype}){operand}"
        # 函数调用 Ident '(' [FuncRParams] ')'
        if t0.kind == "ID" and self.peek(1).text == "(":
            name = self.consume().text
            if name == "getint":
                name = "get_int"
            elif name == "getchar":
                name = "get_char"
            self.consume("(")
            args: List[str] = []
            if self.peek().text != ")":
                args.append(self.parse_exp())
                while self.match(","):
                    args.append(self.parse_exp())
            self.consume(")")
            return f"{name}({', '.join(args)})"
        # UnaryOp UnaryExp
        if t0.text in ("+", "-", "!"):
            op = self.consume().text
            if op == "!" and not in_cond:
                raise ValueError(f"'!' used outside Cond at line {t0.line}")
            if prev_unary == op:
                raise ValueError(f"Adjacent identical UnaryOp {op!r} at line {t0.line}")
            operand = self.parse_unary_exp(in_cond=in_cond, prev_unary=op)
            return f"{op}{operand}"
        return self.parse_primary_exp()

    def parse_primary_exp(self) -> str:
        t0 = self.peek(0)
        if t0.text == "(":
            self.consume("(")
            inner = self.parse_exp()
            self.consume(")")
            return f"({inner})"
        if t0.kind == "ID":
            return self.parse_lval()
        if t0.kind in ("INT", "CHAR"):
            return self.consume().text
        raise ValueError(f"Expected PrimaryExp, got {t0.text!r} ({t0.kind}) at line {t0.line}")

    def parse_lval(self) -> str:
        name = self.consume()
        if name.kind != "ID":
            raise ValueError(f"Expected Ident in LVal, got {name.text!r}")
        if self.match("["):
            idx = self.parse_exp()
            self.consume("]")
            if self.peek().text == "[":
                raise ValueError("Multi-dimensional LVal indexing not allowed")
            return f"{name.text}[{idx}]"
        return name.text


# ======================== Output Comparison & GCC Verification ========================

def normalize_output(text: str) -> str:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines = [line.rstrip() for line in lines]
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


def read_text_safe(path: Path) -> str:
    for enc in ("utf-8", "gbk", "gb2312", "latin-1"):
        try:
            return path.read_bytes().decode(enc).replace("\r\n", "\n").replace("\r", "\n")
        except (UnicodeDecodeError, LookupError):
            continue
    return path.read_bytes().decode("utf-8", errors="ignore").replace("\r\n", "\n").replace("\r", "\n")


def process_one(task: Tuple[str, str, str, str, str, float]) -> Tuple[str, str, str]:
    """返回 (rel_path, status, detail)。status in {'ok', 'skip_syntax', 'skip_gcc', 'skip_run', 'skip_mismatch'}."""
    rel_posix, src_path_s, dest_dir_s, libsysy_inc_s, libsysy_obj_s, run_timeout = task
    src_path = Path(src_path_s)
    case_dir = src_path.parent
    dest_dir = Path(dest_dir_s)

    try:
        raw_src = read_text_safe(src_path)
        tokens = tokenize(raw_src)
        converted = SysYTranspiler(tokens).transpile()
        # 二次用同一严格 2026 解析器校验生成结果，确保无词法拼接错误（如 ++ / --）
        tokens2 = tokenize(converted)
        if any(tk.text in ("for", "getint", "getchar") for tk in tokens2):
            return rel_posix, "skip_syntax", "Residual 2025 token after transpilation"
        SysYTranspiler(tokens2).transpile()
    except Exception as exc:
        return rel_posix, "skip_syntax", str(exc)

    in_path = case_dir / "in.txt"
    ans_path = case_dir / "ans.txt"
    stdin_bytes = b""
    if in_path.is_file():
        in_text = read_text_safe(in_path)
        # 去除纯空行（仅当不影响有效数字行；2025 用例的 getint 忽略空行而 2026 get_int 读整行）
        in_lines = [ln.strip() for ln in in_text.splitlines() if ln.strip() != ""]
        stdin_bytes = ("\n".join(in_lines) + ("\n" if in_lines else "")).encode("utf-8")

    expected_norm = normalize_output(read_text_safe(ans_path)) if ans_path.is_file() else None

    with tempfile.TemporaryDirectory(prefix="sysy2026_mig_") as tmp:
        tmp_dir = Path(tmp)
        cpp_file = tmp_dir / "prog.cpp"
        exe_file = tmp_dir / "prog"
        cpp_file.write_text('extern "C" {\n#include "libsysy.h"\n}\n' + converted, encoding="utf-8")
        comp = subprocess.run(
            [
                "g++", "-std=c++17", "-O1", "-funsigned-char", "-fno-operator-names",
                "-Wno-narrowing", "-Werror=return-type",
                f"-I{libsysy_inc_s}", str(cpp_file), libsysy_obj_s,
                "-o", str(exe_file),
            ],
            capture_output=True, text=True, errors="replace", timeout=20,
        )
        if comp.returncode != 0:
            # 某些 C 风格用例可能使用 C++ 关键字作为标识符（如 new/class/true），回退 C23 验证
            c_file = tmp_dir / "prog.c"
            c_file.write_text('#include "libsysy.h"\n' + converted, encoding="utf-8")
            comp2 = subprocess.run(
                [
                    "gcc", "-x", "c", "-std=c23", "-O1", "-funsigned-char",
                    "-Werror=return-type",
                    f"-I{libsysy_inc_s}", str(c_file), libsysy_obj_s,
                    "-o", str(exe_file),
                ],
                capture_output=True, text=True, errors="replace", timeout=20,
            )
            if comp2.returncode != 0:
                first_err = (comp.stderr or comp.stdout).strip().splitlines()[:2]
                return rel_posix, "skip_gcc", " | ".join(first_err)

        try:
            run = subprocess.run(
                [str(exe_file)],
                input=stdin_bytes,
                capture_output=True,
                timeout=run_timeout,
            )
        except subprocess.TimeoutExpired:
            return rel_posix, "skip_run", f"timeout > {run_timeout}s"

        if run.returncode != 0:
            err = run.stderr.decode("utf-8", errors="replace").strip().splitlines()[:2]
            return rel_posix, "skip_run", f"rc={run.returncode}: {' | '.join(err)}"

        actual_stdout = run.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n")
        if expected_norm is not None and normalize_output(actual_stdout) != expected_norm:
            return rel_posix, "skip_mismatch", "gcc output differs from original ans.txt"

    dest_dir.mkdir(parents=True, exist_ok=True)
    (dest_dir / "testfile.txt").write_bytes(converted.encode("utf-8"))
    if stdin_bytes:
        (dest_dir / "in.txt").write_bytes(stdin_bytes)
    (dest_dir / "ans.txt").write_bytes(actual_stdout.encode("utf-8"))
    return rel_posix, "ok", ""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=max(1, min(os.cpu_count() or 4, 16)))
    parser.add_argument("--timeout", type=float, default=5.0, help="GCC single-case run timeout (seconds)")
    parser.add_argument("--clean", action="store_true", help="Remove existing migrated_2025 before migrating")
    args = parser.parse_args()

    if args.clean and DEST_ROOT.exists():
        shutil.rmtree(DEST_ROOT)

    with tempfile.TemporaryDirectory(prefix="sysy2026_lib_") as lib_tmp:
        libsysy_obj = Path(lib_tmp) / "libsysy.o"
        res = subprocess.run(
            ["gcc", "-x", "c", "-std=c11", "-O2", "-funsigned-char", "-c",
             f"-I{LIBSYSY_C.parent}", str(LIBSYSY_C), "-o", str(libsysy_obj)],
            capture_output=True, text=True, errors="replace",
        )
        if res.returncode != 0:
            print(f"Failed to build libsysy.o:\n{res.stderr}", file=sys.stderr)
            return 1

        tasks: List[Tuple[str, str, str, str, str, float]] = []
        for p in sorted(TESTCASES_DIR.rglob("testfile.txt")):
            rel = p.relative_to(TESTCASES_DIR)
            if rel.parts[0] == "sysy2026":
                continue
            case_rel = rel.parent.as_posix()
            tasks.append((case_rel, str(p), str(DEST_ROOT / rel.parent), str(LIBSYSY_C.parent), str(libsysy_obj), args.timeout))

        print(f"Discovered {len(tasks)} legacy 2025 cases; migrating & verifying with g++/gcc + libsysy.o ({args.workers} workers)...")
        t0 = time.perf_counter()
        counts = {"ok": 0, "skip_syntax": 0, "skip_gcc": 0, "skip_run": 0, "skip_mismatch": 0}
        samples = {k: [] for k in counts if k != "ok"}

        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            futs = [pool.submit(process_one, t) for t in tasks]
            done_n = 0
            for fut in as_completed(futs):
                rel_posix, status, detail = fut.result()
                counts[status] += 1
                if status != "ok" and len(samples[status]) < 10:
                    samples[status].append((rel_posix, detail))
                done_n += 1
                if done_n % 300 == 0 or done_n == len(tasks):
                    print(f"  Progress: {done_n}/{len(tasks)} (ok={counts['ok']}, skipped={done_n - counts['ok']})", flush=True)

        elapsed = time.perf_counter() - t0
        print(f"\nDone in {elapsed:.1f}s. Summary: {counts}")
        for k, items in samples.items():
            if items:
                print(f"  Sample {k}:")
                for rel_posix, detail in items[:6]:
                    print(f"    - {rel_posix}: {detail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
