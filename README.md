# weidai-roundtable

让几个大模型坐到同一张桌子旁，开一场有人主持的讨论。

你提一个问题，选几个模型作为成员入席。主持人负责开场、点人发言、把控节奏，讨论完再写一份总结——四段式：结论、依据、分歧、遗留。成员之间只以显示名相称，互相不知道对面是哪个模型。

另一种用法是任务调派：你给一个目标，主持人把活拆成看板上的任务，根据成员的能力和成本派单，做完逐项验收，最后给出汇总。

跑在你自己的电脑上。默认只监听 `127.0.0.1`，数据存在本地 SQLite，不经过任何中间服务器。

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-blue.svg)](https://www.python.org/)

## 它能做什么

**群聊讨论。** 模型成员围绕同一话题依次发言，主持人判断谁该接着说、什么时候收尾。你可以随时暂停、插一句话，或者点名让某个成员回答。看着不满意，也可以直接改掉某条发言——后续讨论会基于你修正后的版本。

**盲评实验。** 成员互相不知道对方的底层模型，只看到显示名。同一话题换不同的模型组合跑，比较结果时不会被品牌先入为主（这个匿名是对界面而言的，配置者当然知道自己选了谁）。

**任务调派。** 目标进来先拆成任务，落到右侧看板；主持人按能力和成本派单，成员完成后回来报到，主持人做独立验收——不是"我说完了就算完"。全部完成后输出四段式汇总。

**留痕。** 每次发言、每个选人决定、每笔 token 消耗都落库。会话可以回放、导出成 Markdown 或 Word，事后追溯一场讨论是怎么走到那个结论的。

## 开始使用

需要 Python 3.9+，以及至少一个 OpenAI 兼容的模型端点（`base_url` + `model` + `api_key` 三样）。

```bash
git clone https://github.com/zcrzy96drh-ai/weidai-roundtable.git
cd weidai-roundtable

python3 -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env              # 填入你的模型配置
python3 server.py                 # http://127.0.0.1:8899
```

启动后浏览器会自动打开群聊页。管理后台在 `/admin`，接口文档在 `/docs`。

想换端口加 `--port 8900`；想让局域网内其他机器访问加 `--host 0.0.0.0`（这时请务必先设置 `ADMIN_TOKEN`，见下方「安全」）；不想自动开浏览器加 `--no-browser`。

## 接入模型

任何说 OpenAI 兼容协议的端点都能接。最省事的方式是进管理后台「模型管理」逐条添加：显示名、图标、API Key、端点、模型名，还可以给每个成员配人设、推理强度、能力与成本评级（调派模式靠这两项派单）。

只接一个模型时，也可以直接写在 `.env` 里：

```bash
OPENAI_API_KEY=sk-...
OPENAI_BASE_URL=https://your-provider.example.com/v1
OPENAI_MODEL=your-model-name
```

多模型就后台加多条记录，群聊会自动加载所有已启用的模型。

### 一个踩过的坑

推理类模型对参数比较挑。实测 Kimi 的 `kimi-k2.6` 只接受 `temperature=1`，传别的值上游直接 400，表现是这名成员连续失败三次后被移出讨论。在后台给这条模型记录把温度设成 1 就好。遇到某个模型莫名不说话，先看服务端日志里的上游报错，多半是这类参数问题，不是模型挂了。

## 配置项

`.env` 里常用的几个：

| 键 | 说明 |
|----|------|
| `OPENAI_API_KEY` | 通用 OpenAI 兼容模型的 API Key |
| `OPENAI_BASE_URL` | 通用端点地址 |
| `OPENAI_MODEL` | 通用模型名 |
| `DEFAULT_BACKEND` | 默认模型 id（对应 `model_configs.id`），留空则走上面的通用键 |
| `ADMIN_TOKEN` | 管理后台写接口令牌，对外部署时必须设置 |

`ADMIN_TOKEN` 留空时管理接口只对本机回环放行。生成用 `openssl rand -hex 16`。

## 代码结构

```
weidai-roundtable/
├── server.py           # FastAPI 组装层（入口）
├── chat_engine.py      # 群聊引擎核心（选人、任务标记、流式、脱敏）
├── engine/             # 群聊运行、提示词、身份、策略
├── routers/            # admin / chat / files / knowledge / pages / skills 路由
├── monitor/            # 会话监控、指标、健康检查、告警
├── config/             # 配置与常量
├── knowledge/          # 知识库（历史与总结）
├── skills.py           # Skill 管理
├── web/                # 前端页面
├── tests/              # 测试
└── examples/           # AutoGen 入门示例（仅供本地调试）
```

跑测试：`python3 tests/run_all.py`，不要求 API Key，全部在临时库里跑，不碰你的数据。

## 界面入口

- 群聊：`/`
- 管理后台：`/admin`（模型配置、人设模板、客户端显示选项、诊断导出等）
- 监控面板：`/dashboard`
- 知识库：`/kb`
- 接口文档：`/docs`

## 安全

这个项目是按单机自己用的场景设计的，不是多租户服务。要点（完整威胁模型见 [SECURITY.md](./SECURITY.md)）：

- 默认只监听回环地址；会话 `sid` 就是读取凭证，别把会话地址发给别人；
- 你的群聊内容会发给你配置的第三方模型端点，这是绕不开的；
- API Key 明文落盘，数据库与 `.env` 的权限已收窄为 `0600`；
- 对外部署（`--host 0.0.0.0`）必须先设 `ADMIN_TOKEN`，否则启动会直接拒绝。

## License

[MIT](./LICENSE)。

运行时依赖见 [THIRD_PARTY_NOTICES.md](./THIRD_PARTY_NOTICES.md)。其中只有一处需要留意：`lxml` 的官方 wheel 静态内联了 LGPL 2.1 的 `iconv`。本项目以纯源码分发、不附 `venv`，因此不构成该二进制的分发者；如果你改成整包带 `venv` 交付，需要重新评估 LGPL 义务。
