"""
Agent Client - 连接 LLM 与 MCP 工具
"""
import json
import asyncio
from typing import Callable, Optional, AsyncGenerator
from dataclasses import dataclass
from pathlib import Path

try:
    import httpx
except ImportError:
    httpx = None

from .server import SysYToolServer


@dataclass
class AgentConfig:
    """Agent 配置"""
    base_url: str
    api_key: str
    model: str
    
    @classmethod
    def from_dict(cls, data: dict) -> 'AgentConfig':
        return cls(
            base_url=data.get("base_url", "https://api.anthropic.com"),
            api_key=data.get("api_key", ""),
            model=data.get("model", "claude-sonnet-4-20250514")
        )


@dataclass
class Message:
    """消息"""
    role: str  # user, assistant, system, tool_call, tool_result
    content: str
    tool_name: Optional[str] = None
    tool_args: Optional[dict] = None


class AgentClient:
    """Agent 客户端"""
    
    SYSY_2026_RULES = r"""## SysY 2026 文法
- 基本类型为 32 位有符号 int 和 8 位无符号 char，支持这两类的一维数组。函数可返回 int、char 或 void。
- 类型必须严格匹配。混合运算、赋值、传参、返回值需要显式 (int) 或 (char) 转换。char 算术结果按 256 回绕，数组长度和下标必须为 int。
- 字符常量允许可见 ASCII 和 \\n、\\t、\\r、\\0、\\\\、\\'。char 数组支持字符串初始化，字符串中只有 \\n 转义。
- 先写全局声明，再写函数定义，最后写 int main()。有返回值的函数末尾必须显式 return，main 必须 return 0。
- 支持 if、while、switch；switch 的 case 必须是与选择表达式同类型的 int 或 char 字面量，允许贯穿，最多一个 default。break 可用于 while 和 switch，continue 只用于 while。
- const 可声明常量；static 仅用于局部变量，默认初始化为零且保留跨调用状态。
- Exp 是算术表达式。逻辑、关系运算仅用于 Cond，&& 和 || 遵循短路规则。表达式内部的小括号只允许包裹算术表达式。
- 运行时输入用 get_int()、get_char()、get_string(char数组, int长度)；get_int 每次读取一整行。输出用 put_int、put_char、put_string 或 printf，printf 仅支持按类型匹配的 %d、%c、%s。输出函数不会自动换行。
- 允许 while；不要使用 for、do-while、指针、浮点数、多维数组或预处理指令。
"""

    SYSTEM_PROMPT = """你是 SysY 测试用例生成助手。生成合法、有定义行为的运行用例，避免依赖多个实参的求值顺序。{rules}
先独立推导预期输出，保留原有空格和换行。调用 generate_testfile 设置源码，调用 generate_input 设置原样输入（无输入时设置为空字符串），再把预期输出传给 run_compiler。根据返回结果检查源码和预期值。验证通过后，征得用户同意再调用 save_testcase。用中文回复用户。"""

    SYSY_2025_RULES = r"""## SysY 2025 文法
- 仅支持 int、一维 int 数组、const 与局部 static。函数返回 int 或 void；有返回值的函数末尾必须显式 return。
- 循环使用 for。逻辑、关系运算仅用于 Cond。main 在最后定义。
- 使用 getint() 读取整数，输入每行一个整数。printf 仅支持 %d 和 \\n。"""

    def __init__(self, config: AgentConfig, tool_server: SysYToolServer):
        self.config = config
        self.tool_server = tool_server
        self.messages = []
        self._stop_flag = False
    
    def stop(self):
        """停止当前执行"""
        self._stop_flag = True
    
    def reset(self):
        """重置对话"""
        self.messages = []
        self._stop_flag = False
    
    async def chat(self, user_message: str, 
                   on_message: Callable[[Message], None]) -> None:
        """
        发送消息并处理响应
        
        Args:
            user_message: 用户消息
            on_message: 消息回调函数
        """
        if httpx is None:
            on_message(Message("system", "错误: 请安装 httpx 库 (pip install httpx)"))
            return
        
        if not self.config.api_key:
            on_message(Message("system", "错误: 请在配置中设置 API Key"))
            return
        
        self._stop_flag = False
        
        # 添加用户消息
        self.messages.append({
            "role": "user",
            "content": user_message
        })
        on_message(Message("user", user_message))
        
        # Agent 循环
        while not self._stop_flag:
            try:
                response = await self._call_api()
            except Exception as e:
                on_message(Message("system", f"API 调用失败: {e}"))
                break
            
            if response is None:
                break
            
            # 处理响应
            assistant_content = []
            tool_calls = []
            
            for block in response.get("content", []):
                if block.get("type") == "text":
                    text = block.get("text", "")
                    if text:
                        on_message(Message("assistant", text))
                        assistant_content.append(block)
                
                elif block.get("type") == "tool_use":
                    tool_calls.append(block)
                    assistant_content.append(block)
            
            # 保存助手消息
            if assistant_content:
                self.messages.append({
                    "role": "assistant",
                    "content": assistant_content
                })
            
            # 检查是否结束
            if response.get("stop_reason") != "tool_use":
                break
            
            # 处理工具调用
            tool_results = []
            for tool_call in tool_calls:
                if self._stop_flag:
                    break
                
                tool_name = tool_call.get("name", "")
                tool_args = tool_call.get("input", {})
                tool_id = tool_call.get("id", "")
                
                # 显示工具调用
                on_message(Message("tool_call", f"调用 {tool_name}", 
                                   tool_name=tool_name, tool_args=tool_args))
                
                # 执行工具
                result = self.tool_server.call_tool(tool_name, tool_args)
                
                # 显示结果
                on_message(Message("tool_result", result.message,
                                   tool_name=tool_name))
                
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": tool_id,
                    "content": result.message
                })
            
            # 添加工具结果到消息
            if tool_results:
                self.messages.append({
                    "role": "user",
                    "content": tool_results
                })
    
    async def _call_api(self) -> Optional[dict]:
        """调用 API"""
        url = f"{self.config.base_url.rstrip('/')}/v1/messages"
        
        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.config.api_key,
            "anthropic-version": "2023-06-01"
        }
        
        payload = {
            "model": self.config.model,
            "max_tokens": 4096,
            "system": self.SYSTEM_PROMPT.format(rules=(
                self.SYSY_2026_RULES if self.tool_server.standard == "2026" else self.SYSY_2025_RULES
            )),
            "messages": self.messages,
            "tools": self.tool_server.get_tools_schema()
        }
        
        async with httpx.AsyncClient(timeout=120) as client:
            response = await client.post(url, headers=headers, json=payload)
            
            if response.status_code != 200:
                error_text = response.text
                raise Exception(f"HTTP {response.status_code}: {error_text}")
            
            return response.json()
