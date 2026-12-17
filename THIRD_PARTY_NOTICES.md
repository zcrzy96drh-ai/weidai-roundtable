# 第三方组件声明（Third-Party Notices）

本项目自身代码以 **MIT License** 发布（见 `LICENSE`，`pyproject.toml` 中 `license = "MIT"`）。

本文档列出运行时依赖的第三方组件及其许可证，供分发时履行署名与许可提示义务。

> **生成口径**：2026-11-29，由 `venv/lib/python3.13/site-packages/*.dist-info/METADATA`
> 逐包读取实际元数据生成，版本与 `requirements.txt` 一致（56 → 62 项，第 3 批已补全
> 此前遗漏的 6 个传递依赖）。**不采信审核报告中的二手描述**。

---

## 一、需要重点关注的三项

### 1. lxml（BSD-3-Clause）— 内含 LGPL 2.1 组件 ⚠️

`lxml` 本体为 BSD-3-Clause，但其**官方二进制 wheel 静态内联**了若干第三方库，
详见 `lxml-<ver>.dist-info/licenses/LICENSES.txt`：

| 内联组件 | 许可证 | 说明 |
|---|---|---|
| libxml2 | MIT | 无 copyleft |
| zlib | zlib License | 无 copyleft |
| **iconv** | **LGPL 2.1** | **本项目唯一的 copyleft 组件** |

经实测（`nm -gU etree.*.so`）确认 `iconv_open` / `xmlReadMemory` / `inflate`
符号均存在于二进制内，即确为静态内联。

LGPL 2.1 的合规要求：
- **动态链接**使用：只需保留许可文本与出处即可，无需开源本项目；
- **静态链接**分发：需提供「重新链接 LGPL 组件」的手段（通常为提供目标文件或源码）。

**本项目实际交付形态的判断**：`venv/` 不纳入版本控制（`.gitignore:2`），项目以
**纯 Python 源码**分发，依赖由使用者 `pip install -r requirements.txt` 自行安装。
因此 lxml wheel 由**使用者自己从 PyPI 下载**，本项目不是该二进制的分发者，
上述 LGPL 义务不落在本项目头上。

**若未来改为「随包附带 venv 的整包交付」**（例如打包成可双击运行的发行版），
则本项目成为 lxml wheel 的分发者，需就 LGPL 2.1 做额外处理 —— **届时必须
重新评估**。这是本文件唯一需要持续关注的合规项。

另注：lxml 源码包（sdist）含 GPL 许可的 `test.py`（测试运行器），但**官方 wheel
不含该文件**（本项目实测 `find` 无结果），故当前安装形态不涉及 GPL。

### 2. regex（Apache-2.0 AND CNRI-Python）

双许可证，分发时需**同时保留**两份许可文本。由 `tiktoken` 引入。

### 3. pyautogen / AG2（Apache-2.0，含 MIT 部分）

`pyautogen 0.9.0` 是微软 AutoGen 的 fork（AG2），主体 Apache-2.0，
源自原项目的部分代码为 MIT。其 wheel 内附带 `licenses/NOTICE.md`，
分发时需保留 NOTICE。

Apache-2.0 的通行义务：保留 LICENSE 与 NOTICE、标注修改。
其余 Apache-2.0 依赖（openai / docker / requests / python-multipart / diskcache /
distro）同理，本项目均**未修改**这些依赖。

### 4. MPL-2.0 依赖（certifi / tqdm）

- `certifi 2026.7.22` — MPL-2.0
- `tqdm 4.70.0` — MPL-2.0 AND MIT（可选择 MIT 分支）

MPL-2.0 是**文件级** copyleft：仅要求「被修改的 MPL 文件」保持 MPL。
两者均为未修改依赖，不传染本项目代码。

---

## 二、完整依赖清单

以下为 `requirements.txt` 锁定的全部运行时依赖（不含 pip/setuptools/wheel）。

| 包 | 版本 | 许可证 |
|---|---|---|
| annotated-doc | 0.0.6 | MIT |
| annotated-types | 0.7.0 | MIT |
| anyio | 4.12.1 | MIT |
| asyncer | 0.0.8 | MIT |
| certifi | 2026.7.22 | MPL-2.0 |
| charset-normalizer | 3.4.9 | MIT |
| click | 8.2.1 | BSD-3-Clause |
| diskcache | 5.6.3 | Apache-2.0 |
| distro | 1.9.0 | Apache-2.0 |
| dnspython | 2.7.0 | ISC |
| docker | 7.2.0 | Apache-2.0 |
| email-validator | 2.3.0 | Unlicense |
| exceptiongroup | 1.3.1 | MIT |
| fastapi | 0.128.8 | MIT |
| fastapi-cli | 0.0.22 | MIT |
| h11 | 0.16.0 | MIT |
| httpcore | 1.0.9 | BSD-3-Clause |
| httptools | 0.8.0 | MIT |
| httpx | 0.28.1 | BSD-3-Clause |
| idna | 3.18 | BSD-3-Clause |
| Jinja2 | 3.1.6 | BSD-3-Clause |
| jiter | 0.16.0 | MIT |
| lxml | 6.1.3 | BSD-3-Clause（内含 LGPL 2.1 的 iconv，见上） |
| markdown-it-py | 3.0.0 | MIT |
| MarkupSafe | 3.0.3 | BSD-3-Clause |
| mdurl | 0.1.2 | MIT |
| openai | 2.48.0 | Apache-2.0 |
| packaging | 26.3 | Apache-2.0 OR BSD-2-Clause |
| pillow | 13.0.0 | MIT-CMU |
| pyautogen | 0.9.0 | Apache-2.0（含 MIT 部分，见 NOTICE.md） |
| pydantic | 2.13.4 | MIT |
| pydantic_core | 2.46.4 | MIT |
| pydantic-extra-types | 2.11.1 | MIT |
| pydantic-settings | 2.11.0 | MIT |
| Pygments | 2.20.0 | BSD-2-Clause |
| pypdf | 6.16.1 | BSD-3-Clause |
| python-docx | 1.2.0 | MIT |
| python-dotenv | 1.2.1 | BSD-3-Clause |
| python-multipart | 0.0.20 | Apache-2.0 |
| python-pptx | 1.0.2 | MIT |
| PyYAML | 6.0.3 | MIT |
| regex | 2026.1.15 | Apache-2.0 AND CNRI-Python |
| requests | 2.32.5 | Apache-2.0 |
| rich | 15.0.0 | MIT |
| rich-toolkit | 0.20.3 | MIT |
| shellingham | 1.5.4 | ISC |
| sniffio | 1.3.1 | MIT OR Apache-2.0 |
| starlette | 0.49.3 | BSD-3-Clause |
| termcolor | 3.1.0 | MIT |
| tiktoken | 0.13.0 | MIT |
| tomli | 2.4.1 | MIT |
| tqdm | 4.70.0 | MPL-2.0 AND MIT |
| typer | 0.23.2 | MIT |
| typing_extensions | 4.16.0 | PSF-2.0 |
| typing-inspection | 0.4.2 | MIT |
| urllib3 | 2.6.3 | MIT |
| uvicorn | 0.39.0 | BSD-3-Clause |
| uvloop | 0.22.1 | MIT |
| watchfiles | 1.1.1 | MIT |
| websockets | 15.0.1 | BSD-3-Clause |
| xlsxwriter | 3.3.1 | BSD-2-Clause |

**统计**：62 项中 —— MIT 系（MIT / MIT-CMU / PSF-2.0 / ISC / BSD / Apache-2.0 /
Unlicense）共 60 项，MPL-2.0 共 2 项（certifi、tqdm），**Copyleft 实质项 1 项**
（lxml 内联的 iconv，LGPL 2.1，仅在分发二进制时触发义务）。

## 三、前端资源

`web/` 目录下全部为**项目自写**的 HTML/CSS/JS，无外部 CDN 引用、无第三方字体或
脚本的内联拷贝（已实测 `grep` 无 `cdn`/`unpkg`/`jsdelivr`/`googleapis` 引用）。
因此前端部分不存在第三方许可义务。

---

## 四、免责声明

本文档为技术性合规提示，**不构成法律意见**。涉及 LGPL 静态链接、
Apache-2.0 NOTICE 聚合、以及对外的商业分发时，建议在发布前由专业法律顾问复核。
