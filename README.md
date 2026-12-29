# 企业微信审批自动化采集与核验平台 · Mac MVP

依据《企业微信审批自动化采集与核验平台_总体架构设计说明书_V2.0.docx》实现的 Mac 最小可用版本（MVP）。全部数据、OCR、规则、复核记录与报告均保存在本机，**只读采集、不审批、不改单；默认纯本地离线运行**（可选 AI 辅助复核默认关闭，开启后按你配置的模型接口地址运行）。

## 一、最快启动方式（双击）

在 Finder 中双击项目根目录的 **`启动MVP.command`**：

- 自动打开终端并启动本地服务（端口 `8765`），随后自动弹出浏览器进入工作台。
- 首次双击若被 macOS Gatekeeper 拦截：右键 `启动MVP.command` → **打开** → 确认。
- 关闭弹出的终端窗口（或按 `Ctrl+C`）即停止服务。

也可通过命令行启动：

```bash
cd /Users/kyw/project/kimi-project/wecom-auditor
.venv/bin/python -m app.cli serve --port 8765 --open
```

若在 Kimi Work 内预览，可直接使用项目预览卡片（底层执行 `npm run dev`，默认端口 `7100`，支持 `--host` / `--port` 转发）。

## 二、首次打开能看到什么

项目已预置一个完整跑完的演示批次（12 条模拟审批，4 页分页采集）：

1. **核验工作台**
   - 左侧审批列表（支持按编号/申请人/部门搜索、按异常/待复核筛选）。
   - 右侧 6 条版本化规则结论（配置在 `config/rules.yaml`）：
     - `AMOUNT_MATCH` 金额一致性（报销比对去重票据合计；采购核对报价与预算；出差核对行程费用与预算，超预算转人工复核而非直接判错）。
     - `DUPLICATE_VOUCHER` 重复凭证（文件 SHA-256 重复 + 跨审批发票号码重复）。
     - `ATTACHMENT_REQUIRED` 必备附件缺失（按审批类型匹配必备关键词）。
     - `INVOICE_FIELDS` 发票要素完整性（发票号码、开票日期、购买方名称提取及 OCR 置信度阈值 0.72）。
     - `CROSS_FILE_AMOUNT` 跨文件金额一致性。
     - `FILE_SECURITY` 文件安全策略（伪装格式、脚本/可执行文件等拦截）。
   - 点击「查看证据」可预览原图/PDF；图片类 OCR 证据会用**红框精准标出原文行区域**（基于 Tesseract 坐标）。
   - 每条异常可填写复核意见并选择「确认异常 / 误报·不适用 / 信息不足 / 补充说明」；人工复核结论在重跑时保留，并记录审计历史。
   - **模拟中断演练**：模拟跑到第 4 条进程中断 → 点击「续跑选中批次」→ 已下载文件不重下（`download_count=1`）、已解析文件不重复 OCR。
   - **下载 Excel 报告**：包含说明书要求的 8 类工作表及全部规则明细。

2. **模拟企业微信**
   - 直接浏览模拟适配器列表页（分页、关键字过滤）与审批详情，理解桌面适配器接口契约。

3. **导入真实材料**（含 Mac 真实企业微信桥接）
   - **路径 A：上传审批单截图识别（免任何权限）**
     在 Mac 企业微信里打开任意审批详情页，按 `Cmd + Shift + 4` 框选截图（保存到桌面），回到本页点「上传审批单截图识别」。本地 Tesseract 中文 OCR 自动识别金额、审批编号、申请人、部门、单据类型并回填表单；提交后这张截图也会作为表单证据一起归档核验。
   - **路径 B：上传本机文件 / 填写本地文件夹绝对路径**
     支持 PDF（文本层优先，扫描件自动 `pdftoppm` 渲染 + OCR）、图片（PNG/JPG/TIFF）、Word/Excel/PPT（含 DOCX 内嵌图片子节点递归 OCR）、TXT、ZIP（递归嵌套解压，带 Zip Slip/加密/软链/超配额防护）。把从企业微信手动导出的发票、行程单放进一个文件夹即可一键核验。
   - **路径 C：Mac 企业微信窗口截图与 AX 控件树（只读桥接）**
     - 面板实时检测企业微信安装版本、运行 PID、窗口数，以及「辅助功能」「屏幕录制」权限状态。
     - 未授权时：上传审批单截图 OCR 完全不受影响（最省事，推荐先用这个）。
     - 「截取当前企业微信窗口并 OCR」需要**屏幕录制**权限；「导出真实控件树 JSON」需要**辅助功能**权限。点击面板上的授权按钮后，在「系统设置 → 隐私与安全性」中给对应程序（双击 `.command` 启动时是 `终端`，在 Kimi 内启动时是 `Kimi/Python`）打勾，**重启本地服务**后生效。
     - 导出的 AX 控件树 JSON 保存在 `data/diagnostics/`，可用于后续开发 Mac 原生 UI 自动遍历适配器。

4. **运行记录与说明**
   - 查看各批次运行状态、流水线步骤检查点、系统事件与环境自检结果。

### Mac 真实企业微信直连桥接（已在真机验证）

项目根目录另有 **`读取真实企业微信.command`**，双击后通过 macOS **终端（Terminal）** 宿主执行只读采集（`tools/mac_wecom_reader.py`）：

- 这样设计是为了绕开 Kimi 进程对已运行程序权限的 TCC 缓存——权限只需授权给「终端」，即使系统要求重开终端也不会中断 Kimi 对话。
- 采用 **AX 控件树（逐窗口遍历 `AXWindows`，跳过菜单栏）+ 窗口截图本地 OCR** 互补：AX 能读到屏幕滚动区外的精确标签与值，OCR 能补上未通过 AX 暴露值的字段（如部分页面的审批编号）。
- 只读桥接只点击审批卡片/导航入口打开详情页，**绝不点击「同意 / 驳回 / 全部同意 / 提交」按钮**。
- 读取产物保存在 `data/mac_bridge/`（控件树 JSON、详情窗口截图、OCR 文本）；`tools/import_mac_live.py` 会把解析出的真实单据送入 `BatchRunner`（`source_app="wecom_mac_live"`）跑 6 条规则并生成 Excel 报告。
- 附件原件获取：附件行悬停后右侧会出现「预览 / 下载 / 打开」图标，点击中间的**下载图标**弹出 macOS 原生保存面板并保存原件（避免 WPS 另存导致 PDF 字节哈希变化）。平台已归档原生下载原件（如 `101,515` 字节的付款申请单 PDF），并在详情页与「官方导出 PDF / 窗口截图」等**采集留档材料**分区展示。

### 企微原生样式工作台与 AI 辅助复核（V2 精简）

- **审批详情（默认页签）**：参照企业微信原生详情窗口布局——头像 + 单据标题 + 蓝色「审批中」状态胶囊，灰标签左 / 深色值右的表单行，金额自动千分位与大写，PDF 红色角标附件卡（点击直接预览原件），底部竖向审批流程时间轴；我们自己的截图/导出件折叠在「采集留档材料」里，不混同申请人上传的凭证。
- **降噪**：顶部 5 个大 KPI 卡片改为一条轻量统计条；左侧列表只保留状态小圆点、单据标题、金额、部门与简短状态；复核备注默认收起，点「处理这条提示 / 写备注」再展开；已通过规则默认折叠。
- **AI 辅助复核（只出建议、不改结论，默认关闭）**：
  - 入口在「核验与复核」页签顶部。只在人工点击「获取 AI 辅助建议」时调用模型，**绝不接入自动采集/规则引擎主链路**；AI 输出不会修改 `AuditResult.status`，金额比对与 SHA-256/发票号查重始终由本地代码用 Decimal / 哈希精确计算。
  - 未开启时可在界面点「预览建议样式」查看卡片交互（明确标注为本地模板生成的界面示例，非大模型输出，且不写盘覆盖真实建议）。
  - 开启方式（支持本机 Ollama 或内网 OpenAI 兼容接口）：
    1. 本机安装并启动 Ollama：`ollama pull qwen2.5:7b && ollama serve`（本机当前未安装 Ollama，因此尚未跑过真实大模型推理）。
    2. 编辑 `config/app.yaml` 的 `ai_assist`：设 `enabled: true`，核对 `base_url`（默认 `http://127.0.0.1:11434/v1`）与 `model`；若用内网接口需密钥，设置环境变量 `AUDITOR_LLM_API_KEY`（或填写 `api_key`）；也可写入已被 Git 忽略的 `config/local.yaml`（格式同 `app.yaml` 嵌套覆盖），避免明文密钥入库。
    3. 重启本地服务。生成的真实建议保存在 `data/ai_reviews/<approval_id>.json`。

## 三、命令行工具

```bash
cd /Users/kyw/project/kimi-project/wecom-auditor

# 环境自检（Python、Tesseract、chi_sim 中文模型、pdftoppm、数据目录）
.venv/bin/python -m app.cli doctor

# 命令行直接跑一批模拟采集与核验
PYTHONPATH=. .venv/bin/python -m app.cli run

# 模拟跑到第 4 条后中断，再按 run_id 断点续跑
PYTHONPATH=. .venv/bin/python -m app.cli run --interrupt-after 4
PYTHONPATH=. .venv/bin/python -m app.cli run --resume-run <run_id>

# 运行测试（13 项端到端与单元测试，含付款金额兜底比对与 AI 接口 mock 测试）
PYTHONPATH=. .venv/bin/python -m pytest -q -p no:cacheprovider
```

## 四、目录与数据说明

- `app/`：本地 HTTP 服务（Python 标准库，无额外 Web 框架依赖）、CLI、无外部 CDN 的单页前端。
- `adapters/`：模拟企业微信适配器、Mac 企业微信只读桥接（Quartz 窗口列表/截图 + ApplicationServices AX 控件树）。
- `ingestion/`：魔数文件识别、安全 ZIP 解压、PDF/Office/图片解析、Tesseract OCR（TSV 行块 + bbox + 置信度）。
- `audit/`：字段归一化、6 条规则引擎、人工复核结论保留。
- `orchestration/`：两级状态机、检查点、下载 SHA-256 原子落盘、断点续跑。
- `reporting/`：多工作表 Excel 核验报告。
- `vendor/tessdata/`：本地中文 `chi_sim` 模型（OCR 完全离线，不调用外部接口）。
- `data/`：SQLite 数据库（`data/database/auditor.db`）、原始归档副本（`data/raw/`）、解析缓存、诊断文件、报告（`data/reports/<日期>/<run_id>/approval_audit.xlsx`）。

如需从零重建虚拟环境（本机已装好 `.venv`，一般不需要）：

```bash
/opt/homebrew/bin/python3.12 -m venv .venv
.venv/bin/pip install -r requirements/base.txt -r requirements/dev.txt
```

系统工具依赖（本机已通过 Homebrew 安装）：`tesseract`、`poppler`（提供 `pdftoppm`）。

## 五、明确边界（尚未实现 / 未验证）

1. **Mac 真实企业微信遍历目前为半自动只读桥接**：已实测通过「终端（Terminal）」宿主权限读取真实 AX 控件树、官方导出 PDF 文本层、附件行原生下载按钮落盘原件（Kimi 主进程自身的 TCC 权限缓存不生效，需经终端宿主执行）。尚未做成无人值守的后台自动翻页/全量扫描调度器；说明书指定的正式 UIA 自动化验收环境仍为 Windows 11。
2. **不审批、不改单**：所有桥接能力均为只读（窗口列表、截图、读取 AX 属性），不模拟点击业务按钮，不绕过登录、不注入进程、不读取聊天数据库或令牌。
3. **OCR 字段是候选值而非税务验真**：OCR 提取的发票号、金额用于一致性比对和重复凭证查重，低置信度字段自动转人工复核（`REVIEW`），不代表已做税务局真伪查验。
4. **格式限制**：7z / RAR / 旧版 `.doc`/`.xls` 不做本地深度解析，标记为人工处理；`.bat`/`.ps1`/伪装扩展名文件只做哈希归档登记，绝不执行。
