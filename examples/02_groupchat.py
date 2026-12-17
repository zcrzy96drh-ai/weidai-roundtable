"""
⚠️ 安全警告：本脚本仅供开发调试使用，会在本地执行模型生成的代码，无沙箱与资源限制。
请勿在生产环境或不受信任的输入上运行。

示例 2：GroupChat 多 Agent 群聊协作
多个 Agent 在群聊中讨论并协同完成任务
"""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from autogen import AssistantAgent, UserProxyAgent, GroupChat, GroupChatManager
from config.settings import get_llm_config


def main():
    llm_config = get_llm_config()

    # === 定义多个专业 Agent ===

    planner = AssistantAgent(
        name="planner",
        system_message="你是项目规划专家。把用户需求分解为可执行的步骤，分配给对应专家。",
        llm_config=llm_config,
    )

    engineer = AssistantAgent(
        name="engineer",
        system_message="你是高级软件工程师。负责编写代码实现需求，代码放在 ```python 代码块中。",
        llm_config=llm_config,
    )

    reviewer = AssistantAgent(
        name="reviewer",
        system_message="你是代码审查专家。审查 engineer 的代码，指出问题并给出修改建议。",
        llm_config=llm_config,
    )

    writer = AssistantAgent(
        name="writer",
        system_message="你是技术文档撰写人。当代码最终确定后，为它写清晰的使用说明。",
        llm_config=llm_config,
    )

    user_proxy = UserProxyAgent(
        name="user_proxy",
        human_input_mode="NEVER",
        code_execution_config={"work_dir": "coding", "use_docker": False},
    )

    # === 创建群聊 ===
    groupchat = GroupChat(
        agents=[user_proxy, planner, engineer, reviewer, writer],
        messages=[],
        max_round=12,
        speaker_selection_method="round_robin",  # 轮流发言；也可用 "auto" 让 LLM 选择
    )

    manager = GroupChatManager(
        name="manager",
        groupchat=groupchat,
        llm_config=llm_config,
    )

    # === 启动群聊 ===
    print("=" * 60)
    print("GroupChat 多 Agent 协作演示")
    print("参与者: planner, engineer, reviewer, writer")
    print("=" * 60)

    user_proxy.initiate_chat(
        manager,
        message=(
            "我需要一个 Python 工具模块 `text_utils.py`，包含以下功能：\n"
            "1. count_words(text: str) -> int  统计单词数\n"
            "2. extract_emails(text: str) -> list[str]  提取所有邮箱地址\n"
            "3. summarize(text: str, max_len: int = 100) -> str  简单摘要（取前 N 字符）\n\n"
            "请 planner 先分解任务，然后 engineer 实现，reviewer 审查，writer 写文档。"
        ),
    )


if __name__ == "__main__":
    main()
