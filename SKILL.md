---
name: apparatus_and_technical_route
description: 将给定的非敏感实验装置与技术路线资料转换为可追溯、分层可编辑的装置示意图和技术路线图，交付 SVG、真实 PNG、PDF、部件/端口/连接/步骤对应表及校验记录。适用于按已有资料绘图、局部改名、连线修订、断连或端口检查；不设计实验、不推测缺失参数，也不处理敏感装置资料。
---

# 实验装置与技术路线图

## 目标与边界

只转换用户提供且确认为非敏感的材料。不得新增实验目的、部件、数量、端口、连接、工艺条件、方向、步骤或性能结论。图形布局坐标、线宽和颜色属于绘图参数，不代表空间尺寸、实际安装位置或物理量。材料不足时保留缺口并报告，不以常见装置或领域经验补齐。

## 输入发现与材料检查

1. 从 `/input/case.json` 读取 `case_id`、完整 `output_contract` 及其他约束，从 `/input/task.md` 读取任务正文；若存在 `/app/environment/resources.yaml` 或输入侧 `environment/resources.yaml`，读取实际渲染与导出能力。若平台路径不同，使用调用参数指定的对应路径。
2. 遍历实际输入材料并记录路径、格式、字节数、SHA-256、读取状态与来源定位；不得只按预设文件名寻找材料。论文、附件、表格和原图均可成为来源，但只提取本任务明确给出的内容。
3. 先列检查表：原始材料、允许编辑范围、禁止改动项、目标格式、必须保留字段、待确认项。区分缺材料、内容冲突、无法判定和执行失败。
4. 读取 `resources/input_schema.json`，在 `/app/work/apparatus_spec.json` 建立规范化规格。每个部件、端口、连接和步骤必须具有稳定 ID 与来源；来源须能定位到材料路径及页、段、表、图或数据行列。一个来源可支持多个对象，但不能用任务题名代替出处。
5. 将关系分为 `material`（物料流）、`signal`（信号流）和 `sequence`（先后关系）。只有材料明确给出的方向才能写为有向；未给方向时使用 `direction: "undirected"` 并列入局限。串并联、回路、交叉无连接由端口拓扑计算，不从线条外观猜测。

## 执行顺序

1. 将原始材料清单写入 `/app/work/source_inventory.json`；需要编辑已有图稿时，先把实际原图的字节级副本保存到 `/app/output/original/source_input/`，不覆盖用户输入。脚本生成的 `original/apparatus_route.*` 是原规范化规格的重建稿，不能冒充实际来源图稿。
2. 用稳定对象 ID 连接来源、规范化对象和输出对象。将抽取与判断写入规格，把绘制、导出和确定性校验交给脚本。
3. 尽早生成首版到 `/app/output`。若有修改，用 `--original-spec` 传入修改前规格、`--spec` 传入修改后规格；脚本保存原稿和修改稿，并生成差异与回退说明。
4. 按端口 ID 连线。校验未知端口、重复 ID、悬空端口、方向冲突、重复编号、漏项、自环、重复连接和未引用对象。交叉处默认无连接；只有同一连接显式经过该节点才表示连接。
5. 统一编号、图例、颜色、箭头和标注。物料流、信号流和先后关系使用不同线型；文字在 SVG 和 PDF 中保持可选，不能将整幅图栅格化后伪装成矢量图。
6. 导出分层可编辑 SVG、真实 PNG 和 PDF，检查文件头、像素尺寸、页数、文本、裁切、重叠与小尺寸可读性。导出失败时保留 SVG 和结构化错误，不生成空文件冒充成功。
7. 复核来源覆盖、端口连接、串并联、回路、交叉无连接、步骤顺序和输出契约。最终 `result.json` 必须原样保留 `case_id` 与 `output_contract` 全字段，并记录主结果、文件、来源、状态、局限、不确定性、版本、修改和人工确认事项。

## 脚本接口

在包根目录执行：

```bash
python scripts/apparatus_route.py \
  --case /input/case.json \
  --task /input/task.md \
  --materials /input \
  --spec /app/work/apparatus_spec.json \
  --work /app/work \
  --output /app/output
```

局部修改时增加 `--original-spec /app/work/apparatus_spec_before.json`。依赖安装与最小示例见 `README.md`，字段定义见 `resources/input_schema.json`。脚本仅使用 Python 标准库解析与生成 SVG；PNG/PDF 导出需要 CairoSVG。若当前环境已有其他渲染器，也必须验证输出而非假定等价。

## 失败分支

- 缺少 `case.json` 或 `task.md`：停止绘制，报告缺失输入；若已能写出结果，则状态为 `failed`。
- 缺少 CairoSVG：仍生成并校验 SVG，`png`/`pdf` 状态为 `unavailable`，总体为 `partial`，明确安装命令。
- 规格含重复 ID、未知端口、缺少来源或非法关系：不输出误导性成图，状态为 `failed`，在 `validation.json` 给出对象定位。
- 悬空端口、无方向或局部断连：若材料本身如此，可输出带警告的图，状态为 `partial` 或 `completed_with_warnings`，不得自动连接。
- 材料冲突：保留各来源及冲突说明，需人工确认；不得静默选择方便解释。
- 个别导出或复核失败：保留已完成成果，记录失败步骤、错误和可恢复方式。

## 输出与复核

默认输出 `apparatus_route.svg/png/pdf`、`original/`（原稿）、`normalized_spec.json`、`correspondence.csv`、`topology.json`、`source_inventory.json`、`validation.json`、`change_log.json`、`export_checks.json` 和 `result.json`。结果中的路径必须指向实际存在文件；未能生成的格式不得声明成功。

复核至少包括：重新解析 SVG 的图层与文本，重新打开 PNG 检查尺寸及非空像素，检查 PDF 文件头和页数，比对所有连接端点与端口，追踪每个对象的来源，核对原稿与修改差异。合成测试只能证明软件路径可运行，不构成真实案例效果、得分或增益证据。
