#!/usr/bin/env python3
"""
生成 2026 SysY 专项极限压测用例（runtime torture + a~n 全量错误处理）。

所有运行时用例均经 g++ -std=c++17 -funsigned-char + 官方 libsysy.c 编译并运行生成权威 ans.txt，
同时经过 migrate_2025_to_2026.py 的严格 2026 文法解析器验证，确保 100% 符合课程文法要求。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from migrate_2025_to_2026 import SysYTranspiler, tokenize

ROOT = SCRIPT_DIR.parent
LIBSYSY_C = ROOT / "tools" / "libsysy.c"
TORTURE_DIR = ROOT / "testcases" / "sysy2026" / "torture_2026"
ERRORS_DIR = ROOT / "testcases" / "sysy2026" / "errors_full"


# ======================== 2026 Runtime Torture Cases ========================
# Each entry: name -> (source_code, stdin_text)

RUNTIME_CASES: Dict[str, Tuple[str, str]] = {
    # 1. Unsigned char 0..255 wrap-around, unsigned div/rem, unsigned cmp (const + dynamic)
    "01_char_unsigned_arith": (
        r"""
char add_c(char a, char b) { return a + b; }
char sub_c(char a, char b) { return a - b; }
char mul_c(char a, char b) { return a * b; }
char div_c(char a, char b) { return a / b; }
char rem_c(char a, char b) { return a % b; }
char neg_c(char a) { return -a; }

int cmp_summary(char a, char b) {
    int r = 0;
    if (a < b) r = r + 1;
    if (a <= b) r = r + 2;
    if (a > b) r = r + 4;
    if (a >= b) r = r + 8;
    if (a == b) r = r + 16;
    if (a != b) r = r + 32;
    return r;
}

int main() {
    int i1 = get_int();
    int i2 = get_int();
    int i3 = get_int();
    char a = (char)i1;
    char b = (char)i2;
    char c = (char)i3;

    printf("wrap: %d %d %d %d\n",
        (int)add_c(a, b),
        (int)sub_c(b, a),
        (int)mul_c(a, c),
        (int)neg_c(b));

    printf("udiv: %d %d %d %d\n",
        (int)div_c(a, c),
        (int)rem_c(a, c),
        (int)div_c((char)255, (char)2),
        (int)rem_c((char)255, (char)10));

    printf("ucmp: %d %d %d %d\n",
        cmp_summary(a, b),
        cmp_summary((char)128, (char)127),
        cmp_summary((char)255, (char)0),
        cmp_summary(c, c));

    // Loop with unsigned char wrap-around
    char k = (char)250;
    int sum = 0;
    int steps = 0;
    while (steps < 12) {
        sum = sum + (int)k;
        k = k + (char)1;
        steps = steps + 1;
    }
    printf("loop_wrap: %d %d\n", sum, (int)k);
    return 0;
}
""",
        "250\n10\n7\n",
    ),

    # 2. ConstExp casts, char escapes, explicit cast chains
    "02_char_const_eval_and_cast": (
        r"""
const char C_NL = '\n';
const char C_TAB = '\t';
const char C_CR = '\r';
const char C_NUL = '\0';
const char C_BS = '\\';
const char C_SQ = '\'';
const char C_HI = (char)300;
const char C_NEG = (char)(-1);
const int LEN = (int)C_HI - 40;
const int CA[4] = {(int)'A', (int)C_NL, (int)C_NEG, (int)(char)(255 + 2)};
const char CB[5] = {(char)65, (char)255, (char)0, (char)128};

int main() {
    int x = get_int();
    int y = get_int();
    char cx = (char)x;
    char cy = (char)y;
    int arr[LEN];
    int i = 0;
    while (i < LEN) {
        arr[i] = i * 3 + (int)CB[i % 4];
        i = i + 1;
    }
    printf("esc: %d %d %d %d %d %d\n",
        (int)C_NL, (int)C_TAB, (int)C_CR, (int)C_NUL, (int)C_BS, (int)C_SQ);
    printf("const: %d %d %d %d %d %d\n",
        (int)C_HI, (int)C_NEG, CA[0], CA[1], CA[2], CA[3]);
    printf("cast: %d %d %d %d\n",
        (int)cx, (int)cy, (int)(char)(int)(char)(x + y), arr[LEN - 1]);
    put_char(C_BS);
    put_char(C_SQ);
    put_char(C_NL);
    return 0;
}
""",
        "-5\n305419896\n",
    ),

    # 3. String initialization (zero-pad, truncation without NUL), global/local/static char arrays, get_string/get_char
    "03_char_string_init_and_io": (
        r"""
const char G_PAD[8] = "hi\n";
const char G_TRUNC[3] = "ABCDE";
char g_mut[6] = "ab";
char g_zero[4];

void dump_bytes(char s[], int n) {
    int i = 0;
    while (i < n) {
        printf("%d", (int)s[i]);
        if (i + 1 < n) {
            printf(",");
        }
        i = i + 1;
    }
    printf("\n");
    return;
}

int main() {
    char loc_pad[6] = "ok";
    char loc_trunc[2] = "XYZ";
    char guard[4] = "999";
    char loc_arr[5] = {'p', 'q'};
    static char st_str[5] = "st";
    static char st_zero[3];

    put_string(loc_pad);
    put_char('\n');
    put_string(g_mut);
    put_char('\n');
    put_string(st_str);
    put_char('\n');

    dump_bytes(loc_trunc, 2);
    dump_bytes(guard, 4);
    dump_bytes(loc_arr, 5);
    dump_bytes(g_zero, 4);
    dump_bytes(st_zero, 3);
    printf("g_const: %d %d %d %d %d\n",
        (int)G_PAD[2], (int)G_PAD[3], (int)G_TRUNC[0], (int)G_TRUNC[1], (int)G_TRUNC[2]);

    char c1 = get_char();
    char c2 = get_char();
    printf("gc: %d %d\n", (int)c1, (int)c2);

    char buf1[10] = "zzzzzzzzz";
    get_string(buf1, 10);
    put_string(buf1);

    char buf2[4] = "QQQ";
    get_string(buf2, 4);
    dump_bytes(buf2, 4);

    // max_len <= 0 must not touch buffer
    char buf3[4] = "ABC";
    get_string(buf3, 0);
    get_string(buf3, -5);
    printf("unchanged: %s\n", buf3);
    return 0;
}
""",
        "Z\nhello\n123456\nignore0\nignore_neg\n",
    ),

    # 4. Switch torture: fall-through, default-before-case, empty cases, empty switch, char switch,
    #    nested switch, switch inside while with break vs continue, all-return switch
    "04_switch_torture": (
        r"""
int classify(int x) {
    switch (x) {
        case 0:
            return 100;
        case 1:
        case 2:
            return 200;
        default:
            return 300 + x;
    }
    return -1;
}

int default_first(int x) {
    int acc = 0;
    switch (x) {
        default:
            acc = acc + 1000;
        case 1:
            acc = acc + 10;
        case 2:
            acc = acc + 20;
            break;
        case 3:
            acc = acc + 30;
    }
    return acc;
}

int char_switch(char c) {
    int v = 0;
    switch (c) {
        case 'a':
            v = v + 1;
        case 'b':
            v = v + 2;
            break;
        case '\n':
            v = 99;
            break;
        case '\'':
            v = 77;
            break;
        default:
            v = -1;
    }
    return v;
}

int main() {
    int n = get_int();
    int i = 0;
    int total = 0;

    // empty switch
    switch (n) {
    }

    // switch inside while with continue & break & nested switch
    while (i < n) {
        i = i + 1;
        switch (i % 5) {
            case 0:
                continue;
            case 1:
                switch (i % 2) {
                    case 0:
                        total = total + 100;
                        break;
                    case 1:
                        total = total + 1;
                }
                break;
            case 2:
                total = total + 2;
            case 3:
                total = total + 3;
                break;
            default:
                total = total + 40;
        }
        total = total + 1000;
    }

    printf("loop: %d\n", total);
    printf("cls: %d %d %d %d\n", classify(0), classify(1), classify(2), classify(9));
    printf("df: %d %d %d %d\n", default_first(99), default_first(1), default_first(2), default_first(3));
    printf("cs: %d %d %d %d %d\n",
        char_switch('a'), char_switch('b'), char_switch('\n'), char_switch('\''), char_switch('z'));
    return 0;
}
""",
        "12\n",
    ),

    # 5. Static local variables: zero-init, const-init, arrays, shadowing, same name across blocks & funcs, recursion
    "05_static_local_torture": (
        r"""
int x = 1000;

int multi_block_static(int k) {
    static int x = 5;
    static int z;
    x = x + k;
    z = z + 1;
    {
        static int x = 100;
        static char tag = 'A';
        x = x + 2;
        tag = tag + (char)1;
        {
            int x = -1;
            z = z + x;
        }
        if (k == 3) {
            printf("inner: %d %c\n", x, tag);
        }
    }
    return x * 10 + z;
}

int fib_memo(int n) {
    static int memo[25];
    static int computed[25];
    static int calls;
    calls = calls + 1;
    if (n < 0) {
        return calls;
    }
    if (n <= 1) {
        return n;
    }
    if (computed[n] != 0) {
        return memo[n];
    }
    memo[n] = fib_memo(n - 1) + fib_memo(n - 2);
    computed[n] = 1;
    return memo[n];
}

int main() {
    static int arr[5] = {10, 20};
    static char word[6] = "hi";
    int a = multi_block_static(1);
    int b = multi_block_static(2);
    int c = multi_block_static(3);
    printf("mb: %d %d %d global=%d\n", a, b, c, x);
    int f10 = fib_memo(10);
    int f20 = fib_memo(20);
    int fcalls = fib_memo(-1);
    printf("fib: %d %d calls=%d\n", f10, f20, fcalls);
    printf("st_arr: %d %d %d %d %s\n", arr[0], arr[1], arr[2], arr[4], word);
    return 0;
}
""",
        "",
    ),

    # 6. Short-circuit evaluation + side effects + chained rel/eq + guarded div0/OOB + char Cond
    "06_short_circuit_and_cond_torture": (
        r"""
int log_cnt = 0;
int log_buf[64];

int probe(int id, int ret) {
    log_buf[log_cnt] = id;
    log_cnt = log_cnt + 1;
    return ret;
}

int main() {
    int a = get_int();
    int b = get_int();
    int arr[4] = {10, 20, 30, 40};

    // Guarded division by zero & OOB array access
    int safe = 0;
    if (a != 0 && 100 / a > 5) {
        safe = safe + 1;
    }
    if (a == 0 || 100 / a > 5) {
        safe = safe + 2;
    }
    if (b >= 0 && b < 4 && arr[b] == 30) {
        safe = safe + 4;
    }
    if (b < 0 || b >= 4 || arr[b] == 999) {
        safe = safe + 8;
    }

    // Complex nested && and || order verification (no parenthesized Cond in SysY grammar)
    if (probe(1, 0) && probe(2, 1) || probe(3, 1) && probe(4, 0) || probe(5, 1)) {
        safe = safe + 16;
    }
    if (!probe(6, 0) && probe(7, 1) || probe(8, 1)) {
        safe = safe + 32;
    }

    // Chained comparisons (left-associative: (1 < 2) < 2 -> 1 < 2 -> 1; (3 == 3) == 1 -> 1)
    int chain = 0;
    if (1 < 2 < 2) chain = chain + 1;
    if (3 == 3 == 1) chain = chain + 2;
    if (5 > 2 > 0) chain = chain + 4;
    if (5 > 2 > 1) chain = chain + 8;

    // Char directly in Cond, !char, and char || char (strictly typed)
    char cz = (char)0;
    char cn = (char)200;
    if (!cz) {
        if (cn) {
            chain = chain + 16;
        }
    }
    if (cz || cn) {
        chain = chain + 32;
    }

    // While with short-circuit side effect
    int k = 0;
    while (k < 3 && probe(10 + k, 1)) {
        k = k + 1;
    }

    printf("safe=%d chain=%d log(%d):", safe, chain, log_cnt);
    int i = 0;
    while (i < log_cnt) {
        printf(" %d", log_buf[i]);
        i = i + 1;
    }
    printf("\n");
    return 0;
}
""",
        "0\n5\n",
    ),

    # 7. Calling convention (>4 args, mixed int/char/arrays, recursion) + LARGE stack frame (>32KB)
    "07_stack_args_and_large_frame": (
        r"""
int sum10(int a0, int a1, int a2, int a3, int a4, int a5, char c6, int a7, int arr[], char s[]) {
    int base = a0 + a1 * 2 + a2 * 3 + a3 * 4 + a4 * 5 + a5 * 6 + (int)c6 * 7 + a7 * 8;
    int extra = arr[a0 % 4] + (int)s[a1 % 3];
    if (a0 <= 0) {
        return base + extra;
    }
    return base + extra + sum10(a0 - 1, a1 + 1, a2, a3, a4 + 1, a5 - 1, c6 + (char)1, a7 + 2, arr, s);
}

int big_frame_worker(int p0, int p1, int p2, int p3, int p4, int p5) {
    // 10000 ints = 40000 bytes > 32767 (exceeds signed 16-bit immediate offset!)
    int big[10000];
    int tail_scalar = p4 * 17 + p5 * 31;
    big[0] = p0 + p1;
    big[4999] = p2 + p3;
    big[9999] = tail_scalar;
    int i = 1;
    while (i < 10) {
        big[i * 1000] = big[(i - 1) * 1000] + i + p4;
        i = i + 1;
    }
    return big[0] + big[4999] + big[9000] + big[9999] + tail_scalar;
}

int main() {
    int n = get_int();
    int arr[4] = {11, 22, 33, 44};
    char s[4] = "XYZ";
    int r1 = sum10(n, 1, 2, 3, 4, 5, (char)254, 7, arr, s);
    int r2 = big_frame_worker(1, 2, 3, 4, n, n + 3);
    printf("r1=%d r2=%d\n", r1, r2);
    return 0;
}
""",
        "4\n",
    ),

    # 8. High register pressure + Phi parallel-copy cycles (single cycle, double disjoint cycles, conditional phi)
    "08_reg_pressure_and_phi_cycles": (
        r"""
int helper_call(int x) {
    return x * 3 + 1;
}

int main() {
    int n = get_int();
    // 16 live variables across loop & calls + two disjoint swap cycles
    int v0 = 1, v1 = 2, v2 = 3, v3 = 4;
    int v4 = 5, v5 = 6, v6 = 7, v7 = 8;
    int v8 = 9, v9 = 10, v10 = 11, v11 = 12;
    int v12 = 13, v13 = 14, v14 = 15, v15 = 16;

    int i = 0;
    while (i < n) {
        // Cycle 1: 8-way rotation
        int t = v0;
        v0 = v1; v1 = v2; v2 = v3; v3 = v4;
        v4 = v5; v5 = v6; v6 = v7; v7 = t;

        // Cycle 2: 4-way rotation + conditional swap
        if (i % 2 == 0) {
            int u = v8;
            v8 = v9; v9 = v10; v10 = v11; v11 = u;
            v12 = v12 + v0;
            v13 = v13 ^ 0; // wait: no bitwise in SysY! replaced below
        } else {
            int u = v11;
            v11 = v10; v10 = v9; v9 = v8; v8 = u;
            v13 = v13 + v4;
        }

        // Cross-call liveness for all 16 vars
        v14 = v14 + helper_call(v0 + v8);
        v15 = v15 + v1 + v2 + v3 + v5 + v6 + v7 + v9 + v10 + v11 + v12 + v13;
        i = i + 1;
    }
    printf("%d %d %d %d %d %d %d %d\n", v0, v1, v2, v3, v4, v5, v6, v7);
    printf("%d %d %d %d %d %d %d %d\n", v8, v9, v10, v11, v12, v13, v14, v15);
    return 0;
}
""".replace("v13 = v13 ^ 0; // wait: no bitwise in SysY! replaced below", "v13 = v13 - v1;"),
        "15\n",
    ),

    # 9. ConstArithmetic signed/unsigned magic div/rem, two-shift multiply, INT_MIN edge cases
    "09_const_arith_div_mul_torture": (
        r"""
int test_divs(int x) {
    int h = 0;
    h = h + (x / 1) + (x % 1);
    h = h + (x / (-1)) + (x % (-1));
    h = h + (x / 2) + (x % 2);
    h = h + (x / (-2)) + (x % (-2));
    h = h + (x / 3) + (x % 3);
    h = h + (x / (-3)) + (x % (-3));
    h = h + (x / 5) + (x % 5);
    h = h + (x / (-5)) + (x % (-5));
    h = h + (x / 7) + (x % 7);
    h = h + (x / 9) + (x % 9);
    h = h + (x / 10) + (x % 10);
    h = h + (x / 16) + (x % 16);
    h = h + (x / (-16)) + (x % (-16));
    h = h + (x / 100) + (x % 100);
    h = h + (x / 1024) + (x % 1024);
    h = h + (x / 998244353) + (x % 998244353);
    h = h + (x / 1000000007) + (x % 1000000007);
    return h;
}

int test_muls(int x) {
    int h = 0;
    h = h + x * 0 + x * 1 + x * (-1);
    h = h + x * 2 + x * (-2) + x * 3 + x * (-3);
    h = h + x * 4 + x * 5 + x * 6 + x * 7 + x * 8 + x * 9;
    h = h + x * 10 + x * 12 + x * 15 + x * 16 + x * 17 + x * 18;
    h = h + x * 24 + x * 30 + x * 31 + x * 32 + x * 33;
    h = h + x * 63 + x * 64 + x * 65 + x * 100 + x * 127 + x * 128;
    h = h + x * (-5) + x * (-7) + x * (-9) + x * (-15) + x * (-16);
    return h;
}

int main() {
    int n = get_int();
    int i = 0;
    while (i < n) {
        int x = get_int();
        printf("x=%d d=%d m=%d\n", x, test_divs(x), test_muls(x));
        i = i + 1;
    }
    // Dynamic INT_MIN checks (avoiding INT_MIN / -1 UB)
    int min_val = get_int();
    printf("min: %d %d %d %d %d %d\n",
        min_val / 2, min_val % 2, min_val / 3, min_val % 3, min_val / 10, min_val % 10);
    return 0;
}
""",
        "7\n0\n1\n-1\n7\n-7\n123456789\n-123456789\n-2147483648\n",
    ),

    # 10. Aliasing, MemoryOptimization, LICM, GVN, Global2Local, ReadOnlyArray, WriteOnlyDSE
    "10_aliasing_and_memory_opt_torture": (
        r"""
const int RO_INT[6] = {10, 20, 30, 40, 50, 60};
const char RO_CHAR[6] = "hello";
int g_arr[8] = {1, 2, 3, 4, 5, 6, 7, 8};
int g_scalar = 42;
int g_dead[4];

int alias_mutate(int a[], int b[], int n) {
    int s = 0;
    int i = 0;
    while (i < n) {
        int before = b[i];
        a[i] = a[i] + 10;
        int after = b[i];
        s = s + before + after;
        i = i + 1;
    }
    return s;
}

int alias_global(int p[], int idx) {
    int x = g_arr[idx];
    p[idx] = p[idx] * 3;
    int y = g_arr[idx];
    return x + y;
}

int main() {
    int k = get_int();
    int loc_dead[4];
    loc_dead[0] = k + 1;
    loc_dead[1] = k + 2;
    g_dead[0] = k + 3;

    // Same array passed to both parameters -> MUST alias!
    int s1 = alias_mutate(g_arr, g_arr, 5);
    // Global passed as parameter -> MUST alias with g_arr!
    int s2 = alias_global(g_arr, k % 8);

    // Read-only global array constant & dynamic index reads
    int s3 = RO_INT[0] + RO_INT[5] + RO_INT[k % 6] + (int)RO_CHAR[1] + (int)RO_CHAR[k % 5];

    // Global scalar only touched in main (tests Global2Local)
    int i = 0;
    while (i < k) {
        g_scalar = g_scalar + i;
        i = i + 1;
    }

    printf("%d %d %d %d %d\n", s1, s2, s3, g_scalar, g_arr[k % 8]);
    return 0;
}
""",
        "7\n",
    ),

    # 11. Counted loops (constant & dynamic bounds, triangular sums, alternating, geometric,
    #     zero-trip, negative step, non-unit step, <= / >= / !=, large immediates in hot loop)
    "11_counted_loops_and_immediates": (
        r"""
int dyn_tri(int n) {
    int i = 0;
    int s = 0;
    while (i < n) {
        s = s + i;
        i = i + 1;
    }
    return s;
}

int dyn_tri_le(int n) {
    int i = 1;
    int s = 0;
    while (i <= n) {
        s = s + i * 3 + 7;
        i = i + 1;
    }
    return s;
}

int dyn_down_gt(int n) {
    int i = n;
    int s = 10;
    while (i > 0) {
        s = s + i;
        i = i - 1;
    }
    return s;
}

int dyn_ne(int start, int end) {
    int i = start;
    int s = 0;
    while (i != end) {
        s = s + i * 2 + 1;
        i = i + 1;
    }
    return s;
}

int const_alternating_and_geom() {
    int i = 0;
    int alt = 5;
    int geo = 3;
    int last = 99;
    while (i < 11) {
        alt = 20 - alt;
        geo = geo * 2;
        last = i * 5 + 1;
        i = i + 1;
    }
    return alt + geo + last;
}

int immediate_boundaries(int x) {
    int r = 0;
    if (x < -32769) r = r + 1;
    if (x <= -32768) r = r + 2;
    if (x < -32768) r = r + 4;
    if (x > 32767) r = r + 8;
    if (x >= 32768) r = r + 16;
    if (x == 65535) r = r + 32;
    if (x != 65536) r = r + 64;
    if (x < 0) r = r + 128;
    if (x <= 0) r = r + 256;
    if (x > 0) r = r + 512;
    if (x >= 0) r = r + 1024;
    if (-32769 < x) r = r + 2048;
    if (32767 < x) r = r + 4096;
    return r;
}

int hot_large_const(int n) {
    int i = 0;
    int acc = 1;
    while (i < n) {
        acc = (acc * 3 + 998244353) % 1000000007;
        i = i + 1;
    }
    return acc;
}

int main() {
    int n = get_int();
    printf("tri: %d %d %d %d\n", dyn_tri(n), dyn_tri(0), dyn_tri(-5), dyn_tri(1));
    printf("le: %d %d %d\n", dyn_tri_le(n), dyn_tri_le(0), dyn_tri_le(1));
    printf("down: %d %d\n", dyn_down_gt(n), dyn_down_gt(-3));
    printf("ne: %d %d\n", dyn_ne(5, 5), dyn_ne(-3, n));
    printf("const: %d\n", const_alternating_and_geom());
    printf("imm: %d %d %d %d %d\n",
        immediate_boundaries(-32770),
        immediate_boundaries(-32768),
        immediate_boundaries(0),
        immediate_boundaries(32768),
        immediate_boundaries(65535));
    printf("hot: %d\n", hot_large_const(n));
    return 0;
}
""",
        "50\n",
    ),

    # 12. GEP fused constant displacements (including boundary 32764 / 32768), char & int array indexing
    "12_gep_and_array_boundary": (
        r"""
int big_g[10000];
char big_c[40000];

int main() {
    int seed = get_int();
    big_g[0] = seed;
    big_g[8191] = seed + 1;   // offset 32764 (fits signed 16-bit)
    big_g[8192] = seed + 2;   // offset 32768 (overflows signed 16-bit!)
    big_g[9999] = seed + 3;

    big_c[0] = (char)seed;
    big_c[32767] = (char)(seed + 10);
    big_c[32768] = (char)(seed + 20);
    big_c[39999] = (char)(seed + 30);

    int sum = big_g[0] + big_g[8191] + big_g[8192] + big_g[9999];
    int csum = (int)big_c[0] + (int)big_c[32767] + (int)big_c[32768] + (int)big_c[39999];
    printf("%d %d\n", sum, csum);
    return 0;
}
""",
        "250\n",
    ),
}


# ======================== Exhaustive 2026 Error-Handling Cases (a ~ n) ========================
# Each entry: name -> (source_code, expected_error_txt)

ERROR_CASES: Dict[str, Tuple[str, str]] = {
    "err_a_illegal_and_or": (
        """int main() {
    if (1 & 2) {
        ;
    }
    while (0 | 0) {
        break;
    }
    return 0;
}
""",
        "2 a\n5 a\n",
    ),

    "err_b_redef_all": (
        """int g = 1;
const int g = 2;
int foo(int p, int p) {
    int p = 3;
    int x = 1;
    const char x = 'a';
    {
        int x = 9;
    }
    return 0;
}
int foo() {
    return 1;
}
int main() {
    return 0;
}
""",
        "2 b\n3 b\n4 b\n6 b\n12 b\n",
    ),

    "err_c_undef_all": (
        """int main() {
    int a = undef_var;
    undef_arr[0] = 1;
    a = undef_func(1, 2);
    return 0;
}
""",
        "2 c\n3 c\n4 c\n",
    ),

    "err_d_param_cnt": (
        """int f0() { return 0; }
int f2(int a, char b) { return a; }
int main() {
    int x = f0(1);
    int y = f2(1);
    int z = f2(1, 'a', 3);
    put_int();
    return 0;
}
""",
        "4 d\n5 d\n6 d\n7 d\n",
    ),

    "err_e_mixed_arith_and_cmp": (
        """int main() {
    int a = 1;
    char c = 'a';
    int arr[3] = {1, 2, 3};
    int r1 = a + c;
    int r2 = c * a;
    if (a < c) { ; }
    if (c == a) { ; }
    int r3 = a + arr;
    return 0;
}
""",
        "5 e\n6 e\n7 e\n8 e\n9 e\n",
    ),

    "err_e_assign_and_return": (
        """int fi() {
    return 'a';
}
char fc() {
    return 1;
}
int main() {
    int a = 0;
    char c = 'x';
    int arr[2] = {1, 2};
    a = c;
    c = a;
    arr = arr;
    return 0;
}
""",
        "2 e\n5 e\n11 e\n12 e\n13 e\n",
    ),

    "err_e_param_types_and_builtins": (
        """void take_i(int x) { return; }
void take_c(char x) { return; }
void take_ia(int a[]) { return; }
void take_ca(char a[]) { return; }
int main() {
    int x = 1;
    char c = 'a';
    int ia[2] = {1, 2};
    char ca[2] = "a";
    take_i(c);
    take_c(x);
    take_i(ia);
    take_ia(x);
    take_ia(ca);
    take_ca(ia);
    put_int(c);
    put_char(x);
    put_string(ia);
    return 0;
}
""",
        "10 e\n11 e\n12 e\n13 e\n14 e\n15 e\n16 e\n17 e\n18 e\n",
    ),

    "err_e_array_and_func_misuse": (
        """int helper() { return 1; }
int main() {
    int bad_len['a'];
    int a[4] = {1, 2, 3, 4};
    int v = 1;
    int x = a['a'];
    int y = v[0];
    int z = v();
    int w = helper + 1;
    return 0;
}
""",
        "3 e\n6 e\n7 e\n8 e\n9 e\n",
    ),

    "err_e_switch_and_printf": (
        """int main() {
    int x = 1;
    char c = 'a';
    int ia[2] = {1, 2};
    switch (x) {
        case 'a': break;
    }
    switch (c) {
        case 1: break;
    }
    printf("%d", c);
    printf("%c", x);
    printf("%s", ia);
    return 0;
}
""",
        "6 e\n9 e\n11 e\n12 e\n13 e\n",
    ),

    "err_f_void_return": (
        """void fv1() {
    return 1;
}
void fv2() {
    return 'a';
}
void fv_ok() {
    return;
}
int main() {
    return 0;
}
""",
        "2 f\n5 f\n",
    ),

    "err_g_missing_return": (
        """int f1() {
}
int f2(int x) {
    if (x > 0) {
        return 1;
    } else {
        return 2;
    }
}
char f3() {
    char c = 'a';
}
int main() {
    int a = 0;
}
""",
        "2 g\n9 g\n12 g\n15 g\n",
    ),

    "err_h_edit_const": (
        """const int CI = 1;
const char CC = 'a';
const int CA[2] = {1, 2};
const char CS[3] = "ab";
int main() {
    CI = 2;
    CC = 'b';
    CA[0] = 3;
    CS[1] = 'c';
    return 0;
}
""",
        "6 h\n7 h\n8 h\n9 h\n",
    ),

    "err_i_missing_semicn": (
        """const int A = 1
int b = 2
int main() {
    b = 3
    printf("hi")
    while (1) {
        continue
        break
    }
    return 0
}
""",
        "1 i\n2 i\n4 i\n5 i\n7 i\n8 i\n10 i\n",
    ),

    "err_j_missing_rparent": (
        """int f(int x {
    return x;
}
int main( {
    int a = f(1;
    int b = (1 + 2;
    char c = (char a;
    if (a > 0 { ; }
    while (a < 0 { ; }
    switch (a { default: break; }
    printf("%d", a;
    return 0;
}
""",
        "1 j\n4 j\n5 j\n6 j\n7 j\n8 j\n9 j\n10 j\n11 j\n",
    ),

    "err_k_missing_rbrack": (
        """const int CA[2 = {1, 2};
int a[3;
void f(int p[) {
    return;
}
int main() {
    int x = a[0;
    return 0;
}
""",
        "1 k\n2 k\n3 k\n7 k\n",
    ),

    "err_l_printf_cnt": (
        """int main() {
    int a = 1;
    printf("no arg", a);
    printf("%d %d", a);
    printf("%d", a, a);
    printf("%d %c %s", a, 'x');
    return 0;
}
""",
        "3 l\n4 l\n5 l\n6 l\n",
    ),

    "err_m_break_continue": (
        """int main() {
    break;
    continue;
    switch (1) {
        case 1:
            continue;
            break;
    }
    while (0) {
        switch (1) {
            case 1:
                continue;
                break;
        }
    }
    return 0;
}
""",
        "2 m\n3 m\n6 m\n",
    ),

    "err_n_switch_dup": (
        """int main() {
    int x = 1;
    switch (x) {
        case 1: break;
        case 1: break;
        default: break;
        default: break;
    }
    char c = 'a';
    switch (c) {
        case 'a': break;
        case 'a': break;
    }
    return 0;
}
""",
        "5 n\n7 n\n12 n\n",
    ),

    "err_multi_redef_func_body_checked": (
        """int dup() {
    return 0;
}
int dup() {
    const int k = 1;
    k = 2;
    return 0;
}
int main() {
    return 0;
}
""",
        "4 b\n6 h\n",
    ),
}


def build_runtime_cases() -> None:
    if TORTURE_DIR.exists():
        shutil.rmtree(TORTURE_DIR)
    TORTURE_DIR.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="sysy2026_torture_") as tmp:
        tmp_dir = Path(tmp)
        libsysy_obj = tmp_dir / "libsysy.o"
        res = subprocess.run(
            ["gcc", "-x", "c", "-std=c11", "-O2", "-funsigned-char", "-c",
             f"-I{LIBSYSY_C.parent}", str(LIBSYSY_C), "-o", str(libsysy_obj)],
            capture_output=True, text=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"libsysy.c build failed:\n{res.stderr}")

        for name, (src, stdin_text) in RUNTIME_CASES.items():
            src_clean = src.lstrip("\n")
            # 1. 严格 2026 文法校验
            toks = tokenize(src_clean)
            if any(tk.text in ("for", "getint", "getchar") for tk in toks):
                raise RuntimeError(f"2025 token in {name}")
            SysYTranspiler(toks).transpile()

            # 2. 用 g++ + libsysy.o 编译运行生成权威 ans.txt
            cpp_file = tmp_dir / f"{name}.cpp"
            exe_file = tmp_dir / name
            cpp_file.write_text('extern "C" {\n#include "libsysy.h"\n}\n' + src_clean, encoding="utf-8")
            comp = subprocess.run(
                ["g++", "-std=c++17", "-O1", "-funsigned-char", "-fno-operator-names",
                 "-fpermissive", "-Wno-narrowing", "-Werror=return-type",
                 f"-I{LIBSYSY_C.parent}", str(cpp_file), str(libsysy_obj), "-o", str(exe_file)],
                capture_output=True, text=True,
            )
            if comp.returncode != 0:
                raise RuntimeError(f"g++ failed on {name}:\n{comp.stderr}")

            run = subprocess.run(
                [str(exe_file)],
                input=stdin_text.encode("utf-8"),
                capture_output=True,
                timeout=10,
            )
            if run.returncode != 0:
                raise RuntimeError(f"run failed on {name} (rc={run.returncode}):\n{run.stderr.decode(errors='replace')}")

            stdout = run.stdout.decode("utf-8").replace("\r\n", "\n")
            case_dir = TORTURE_DIR / name
            case_dir.mkdir(parents=True, exist_ok=True)
            (case_dir / "testfile.txt").write_bytes(src_clean.encode("utf-8"))
            if stdin_text:
                (case_dir / "in.txt").write_bytes(stdin_text.encode("utf-8"))
            (case_dir / "ans.txt").write_bytes(stdout.encode("utf-8"))
            print(f"  [OK runtime] {name} (stdout={len(stdout)}B)")


def build_error_cases() -> None:
    if ERRORS_DIR.exists():
        shutil.rmtree(ERRORS_DIR)
    ERRORS_DIR.mkdir(parents=True, exist_ok=True)

    for name, (src, expected_err) in ERROR_CASES.items():
        case_dir = ERRORS_DIR / name
        case_dir.mkdir(parents=True, exist_ok=True)
        (case_dir / "testfile.txt").write_bytes(src.encode("utf-8"))
        (case_dir / "error.txt").write_bytes(expected_err.encode("utf-8"))
        print(f"  [OK error]   {name} ({len(expected_err.splitlines())} errors)")


def main() -> int:
    print("Generating 2026 runtime torture cases...")
    build_runtime_cases()
    print("Generating 2026 exhaustive error cases (a~n)...")
    build_error_cases()
    print(f"Done: {len(RUNTIME_CASES)} runtime torture cases + {len(ERROR_CASES)} error cases.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
