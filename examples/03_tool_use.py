"""
⚠️ 安全警告：本脚本仅供开发调试使用，会在本地执行模型生成的代码，无沙箱与资源限制。
请勿在生产环境或不受信任的输入上运行。

示例 3：Agent 工具调用
演示如何给 Agent 注册自定义工具函数
"""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autogen import AssistantAgent, UserProxyAgent, register_function
from config.settings import get_llm_config
from typing import Annotated


# ===== 定义工具函数 =====

def get_weather(city: Annotated[str, "城市名称，如 'Beijing', 'Shanghai'"]) -> str:
    """查询城市天气（模拟）"""
    weather_data = {
        "beijing": "北京：晴，32°C，湿度 45%",
        "shanghai": "上海：多云，35°C，湿度 60%",
        "tokyo": "东京：阵雨，28°C，湿度 75%",
    }
    return weather_data.get(city.lower(), f"未找到 {city} 的天气数据")


def calculator(
    expression: Annotated[str, "数学表达式，如 '2+3*4', 'sqrt(16)'"]
) -> str:
    """安全计算数学表达式

    审计修复#21：eval 沙箱可经 __subclasses__ 链逃逸执行任意代码，
    改为 AST 白名单解析——只允许常量/四则运算/幂/取模/一元正负/白名单函数，
    拒绝属性访问、下标、lambda 等一切可能引入对象引用的语法。
    """
    import ast
    import math
    allowed = {"sqrt": math.sqrt, "sin": math.sin, "cos": math.cos, "abs": abs,
               "pow": math.pow, "pi": math.pi, "e": math.e}
    allowed_nodes = (
        ast.Expression, ast.Constant, ast.BinOp, ast.UnaryOp, ast.Call,
        ast.Name, ast.Load, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow,
        ast.Mod, ast.USub, ast.UAdd,
    )
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError:
        return "计算错误: 非法表达式"
    for node in ast.walk(tree):
        if not isinstance(node, allowed_nodes):
            return "计算错误: 不允许的语法（仅支持算术表达式与白名单函数）"
        if isinstance(node, ast.Call):
            fn = node.func
            if not isinstance(fn, ast.Name) or fn.id not in allowed:
                return f"计算错误: 不允许的函数调用"
    try:
        result = eval(compile(tree, "<expr>", "eval"), {"__builtins__": {}}, allowed)
        return f"结果: {result}"
    except Exception as e:
        return f"计算错误: {e}"


def search_docs(
    query: Annotated[str, "搜索关键词"],
    top_k: Annotated[int, "返回结果数"] = 3,
) -> str:
    """搜索技术文档（模拟）"""
    docs = [
        {"title": "AutoGen 快速入门", "url": "/docs/autogen-quickstart"},
        {"title": "多 Agent 协作模式", "url": "/docs/multi-agent-patterns"},
        {"title": "Tool Use 最佳实践", "url": "/docs/tool-use"},
        {"title": "GroupChat 配置指南", "url": "/docs/groupchat"},
    ]
    results = [d for d in docs if query.lower() in d["title"].lower()]
    if not results:
        return f'未找到与 "{query}" 相关的文档'
    return "\n".join(f'- {d["title"]}: {d["url"]}' for d in results[:top_k])


def main():
    llm_config = get_llm_config()

    assistant = AssistantAgent(
        name="assistant",
        system_message="你是一个有用的助手。遇到需要查询天气、计算或搜索文档时，调用对应工具。回答用中文。",
        llm_config=llm_config,
    )

    user_proxy = UserProxyAgent(
        name="user_proxy",
        human_input_mode="NEVER",
        code_execution_config={"work_dir": "coding", "use_docker": False},
    )

    # 注册工具
    register_function(
        get_weather,
        caller=assistant,
        executor=user_proxy,
        description="查询指定城市的天气",
    )
    register_function(
        calculator,
        caller=assistant,
        executor=user_proxy,
        description="安全计算数学表达式",
    )
    register_function(
        search_docs,
        caller=assistant,
        executor=user_proxy,
        description="搜索技术文档",
    )

    print("=" * 50)
    print("Agent 工具调用演示")
    print("=" * 50)

    user_proxy.initiate_chat(
        assistant,
        message="请帮我：\n1. 查一下北京今天天气\n2. 计算 (3 + 5) * 7 - 2\n3. 搜索一下 GroupChat 相关文档",
    )


if __name__ == "__main__":
    main()
