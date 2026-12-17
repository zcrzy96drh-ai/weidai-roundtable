"""
⚠️ 安全警告：本脚本仅供开发调试使用，会在本地执行模型生成的代码，无沙箱与资源限制。
请勿在生产环境或不受信任的输入上运行。

示例 1：最简单的双 Agent 对话
一个 Coder Agent 写代码，一个 Reviewer Agent 审查代码
"""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autogen import AssistantAgent, UserProxyAgent
from config.settings import get_llm_config


def main():
    # 使用默认后端（从 .env 的 DEFAULT_BACKEND 或通用 OPENAI_* 键读取）
    # 也可以显式指定: get_llm_config("模型id")
    llm_config = get_llm_config()

    # Coder Agent：负责编写代码
    coder = AssistantAgent(
        name="coder",
        system_message="你是一位资深 Python 工程师。写出简洁、可读、有注释的代码。代码块用 ```python 包裹。",
        llm_config=llm_config,
    )

    # Reviewer Agent：负责审查代码
    reviewer = AssistantAgent(
        name="reviewer",
        system_message="你是一位严格的代码审查员。检查代码的正确性、性能、安全性，给出具体改进建议。",
        llm_config=llm_config,
    )

    # UserProxy：代表用户，可以执行代码（不需要人工介入）
    user_proxy = UserProxyAgent(
        name="user_proxy",
        human_input_mode="NEVER",
        code_execution_config={
            # 运行时会自动创建 coding/ 目录存放代码与执行产物
            "work_dir": "coding",
            "use_docker": False,
        },
    )

    print("=" * 50)
    print("任务: 写一个函数，判断一个字符串是否是回文")
    print("=" * 50)

    # 先让 Coder 写代码，然后 Reviewer 审查
    user_proxy.initiate_chats([
        {
            "recipient": coder,
            "message": "写一个 Python 函数 is_palindrome(s: str) -> bool，判断字符串是否是回文（忽略大小写和非字母数字字符）。请写出代码。",
            "summary_method": "last_msg",
        },
        {
            "recipient": reviewer,
            "message": "请审查上面 coder 写的代码，从正确性、性能、可读性角度给反馈。",
            "max_turns": 1,
        },
    ])


if __name__ == "__main__":
    main()
