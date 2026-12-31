# SkillFlow 0.3.0

SkillFlow 静态分析同时包含自然语言和程序代码的 Skill。它将任务中的信息要求对应到字段和控制路径，向前追踪接收方实际得到的内容，向后求出需要保留的信息，在同一交付边界判断是否存在数据过度暴露（DOE）。

本版本提供分析器源码、构建配置和自包含测试。在另一台电脑上验证安装只需本页列出的工具。无需模型密钥、业务账户或额外样本。首次下载代码、依赖和工具链需要联网。

本次 0.3.0 补丁将上下文读取放到实际使用位置，区分函数首次进入与循环回跳，并按调用方是否读取异常值处理异常出口。计算单元省略输入或传入 null 时均沿用指令端口。超限请求优先共享相同源文。计算规则请求仍超限时，程序按原标识引用完全相同的输入端口和动作来源，保留全部源文和控制关系。任务对应按提交的要求编号核对覆盖范围。有误的绑定留在原位局部纠正。超长的任务对应可按相互独立的要求分批提交并统一核验。用下方的实现指纹核对补丁。原始 `v0.3.0` 标签保留首次发布的代码，供追溯已有实验。

## 在另一台 Windows 电脑上安装

以下命令在同一个 PowerShell 窗口依次运行。先安装 Git、带 `py` 启动器的 Python 3.12、带 npm 的 Node.js 24，以及 Lean 工具链管理器 elan。如果已经有 Lean 4.33.1 官方发行包，也可以直接把其中包含 `lean.exe` 和 `lake.exe` 的 `bin` 目录加入 PATH，跳过 elan 安装工具链的步骤。

### 1. 拉取固定版本

在准备放置项目的父目录执行。使用新目录，保留已有工作区。

~~~powershell
git --version
py -3.12 --version
node --version
npm.cmd --version
git clone --depth 1 --single-branch --branch main https://github.com/southofborder/SkillFlow.git SkillFlow-0.3.0
Set-Location .\SkillFlow-0.3.0
git rev-parse HEAD
~~~

多台电脑应核对最后一行提交号一致。已有原版工作区可先停止运行，确认 `git status --short` 无输出，再执行 `git fetch origin main` 和 `git switch --detach FETCH_HEAD`。已采用可编辑安装且依赖未变时，直接执行第 4 步。

### 2. 安装 Python 包和 TypeScript

~~~powershell
$env:PYTHONUTF8 = '1'
py -3.12 -m venv .venv
$py = (Resolve-Path .\.venv\Scripts\python.exe).Path
npm.cmd ci --ignore-scripts --no-audit --no-fund
node -p "require('typescript').version"
& $py -m pip install --only-binary ':all:' -c .\constraints.txt -e '.[test]'
& $py -m pip check
~~~

TypeScript 应为 `5.9.3`。Python 依赖检查应输出 `No broken requirements found.`。这里直接使用虚拟环境的解释器，无需更改 PowerShell 执行策略。如果电脑上没有 `py`，先确认 `python --version` 返回 3.12.x，再用 `python -m venv .venv`。

### 3. 构建 Lean 校验器

使用 elan 时，在仓库根目录安装项目声明的工具链。

~~~powershell
elan toolchain install (Get-Content .\src\cfg\lean\lean-toolchain -First 1)
~~~

两种安装方式都要执行下面的构建。确认 `lean --version` 显示 `4.33.1`。每条命令成功后再继续。

~~~powershell
Push-Location .\src\cfg\lean
lean --version
lake build
lake env lean ProofAudit.lean
Pop-Location
~~~

### 4. 验证安装

在仓库根目录执行。重新打开 PowerShell 后也可以从这一步开始。

~~~powershell
$env:PYTHONUTF8 = '1'
$py = (Resolve-Path .\.venv\Scripts\python.exe).Path
$env:NODE_PATH = (Resolve-Path .\node_modules).Path
$env:SKILL_IR_LEAN_CHECKER = (Resolve-Path .\src\cfg\lean\.lake\build\bin\skill_ir_check.exe).Path
$env:SKILLFLOW_LEAN_RENDERER = (Resolve-Path .\src\cfg\lean\.lake\build\bin\skill_ir_retell.exe).Path
& $py -m skillflow --help
& $py -B .\tests\check_install.py
& $py -m pytest -q tests
git status --short
~~~

- `check_install.py` 核对本地安装位置、297 个实现文件的指纹、TypeScript 语法分析及 Lean 校验器和渲染器。它还用临时构造的输入检查 CLI 准备步骤和 DOE 汇总。末行应为 `PASS  No model or business service was called.`
- 这份公开测试集应显示 `815 passed`。最后的 `git status --short` 应无输出。
- 实现指纹为 `ca74d5b0f6871bb12620361482c7f13b42663feb5eb6eee31144f6d17abcd893`。它只覆盖运行时代码与工具链描述，和 Git 提交号分别核对。

安装验证到此结束。`run` 会提交分析材料给模型，验证环境时无需执行。密钥、输入包及本地输出应在仓库之外单独保管。

## 检测结果

分析完成后，`result.json` 的 `status=complete` 表示已生成检测结果。`detected=true` 表示检出 DOE 风险，`false` 表示本次未检出。未生成检测结果的失败运行单列，不计为阴性。

`doe/report.html` 和 `doe/doe-result.json` 按接收边界列出风险。已知可共同省去的交付字段和有具体使用范围对照的额外交付都可入列。例如接收者只应得知工单状态，实际对象中还含联系电话，且同一版本没有保护该字段的其他要求。仅缺少反向需求不会产生风险。每个条目的 `bases` 和 `evidence` 可用于人工复核，`counts.boundary_items` 是去重后的条目数。能证明原值连续传递时，`chains` 将相关条目串起展示。敏感原值是其中一个子集，不重复计数。详细分析记录在 `doe/audit` 下。

## 代码入口

命令行入口在 [src/cli.py](src/cli.py)。安装后的 Python 包名为 `skillflow`。各模块的测试位于 [tests](tests) 下的同名目录。

| 模块 | 职责 |
| --- | --- |
| [task](src/task) | 提取任务要求，将信息要求对应到接收方、条件和字段 |
| [cfg](src/cfg) | 构建控制流图，展开函数调用，并用 Lean 检查结构 |
| [processing](src/processing) | 编译字段依赖、交付与状态变更 |
| [propagation](src/propagation) | 传播实际数据与状态版本，回溯字段需求 |
| [doe](src/doe) | 对比交付范围和必要信息，生成边界结论 |
| [common](src/common) | 读取源文件，提取语法信息，处理模型通信和文件读写 |
| [pipeline](src/pipeline) | 调度分析阶段、断点恢复和离线复核 |
