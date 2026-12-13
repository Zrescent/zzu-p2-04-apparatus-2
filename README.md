# apparatus_and_technical_route

将已有非敏感装置资料规范化后绘制成可追溯图稿。脚本不抽取或推断实验内容；规范化规格中的科学对象必须来自实际材料，来源和局限随成果交付。

## 环境与安装

- Python 3.10–3.12；解析、拓扑检查和 SVG 生成仅使用标准库。
- PNG/PDF 导出与图像复检使用 CairoSVG 和 Pillow。CairoSVG 在不同操作系统可能需要 Cairo 运行库；若导入失败，按本机 CairoSVG 文档安装运行库后重试。

```bash
python -m pip install -r requirements.txt
```

包内无绝对资源路径，安装目录改变后仍可使用。所有运行时新文件写入指定 `--work` 和 `--output`，不修改输入材料。

## 最小输入

`case.json` 至少包含：

```json
{
  "case_id": "synthetic-optical-001",
  "output_contract": {
    "formats": ["svg", "png", "pdf"],
    "required_files": ["apparatus_route.svg", "apparatus_route.png", "apparatus_route.pdf"]
  }
}
```

`task.md` 写明仅按材料转换及允许编辑范围。规范化 `apparatus_spec.json` 的完整字段见 `resources/input_schema.json`。最小可绘制结构包括一个带两个端口的部件、一条无方向连接及一个步骤；实际任务应覆盖材料中的全部对象，而不是截取该最小示例。

```json
{
  "schema_version": "1.0",
  "title": "Synthetic minimal example",
  "components": [
    {
      "id": "C01", "number": "01", "label": "Given unit", "quantity": 1,
      "x": 100, "y": 200,
      "ports": [
        {"id": "P01", "label": "a", "direction": "inout", "side": "left", "offset": 0.5, "source": {"path": "notes.md", "locator": "line 2"}},
        {"id": "P02", "label": "b", "direction": "inout", "side": "right", "offset": 0.5, "source": {"path": "notes.md", "locator": "line 2"}}
      ],
      "source": {"path": "notes.md", "locator": "line 2"}
    }
  ],
  "connections": [],
  "steps": [
    {"id": "S01", "order": 1, "label": "Given step", "component_ids": ["C01"], "connection_ids": [], "source": {"path": "notes.md", "locator": "line 3"}}
  ],
  "limitations": ["Synthetic software example only."]
}
```

悬空端口会被如实警告，不会自动连接。

## 完整调用

```bash
python scripts/apparatus_route.py \
  --case /input/case.json \
  --task /input/task.md \
  --materials /input \
  --spec /app/work/apparatus_spec.json \
  --work /app/work \
  --output /app/output
```

修改已有规格时：

```bash
python scripts/apparatus_route.py \
  --case /input/case.json --task /input/task.md --materials /input \
  --original-spec /app/work/apparatus_spec_before.json \
  --spec /app/work/apparatus_spec_after.json \
  --work /app/work --output /app/output
```

## 预期输出与状态

正常路径生成根目录的 `apparatus_route.svg`、2 倍像素尺寸的 PNG、单页 PDF，以及对应表、拓扑、来源、校验、修改和导出记录；`original/` 保存修改前规范化规格的重建版本。若输入含实际图稿，还须将来源原图字节级复制到 `original/source_input/`，重建稿不替代该副本。`result.json` 原样保留输入的 `case_id` 和 `output_contract`。

- `completed`：生成和自动复检通过，无结构警告。
- `completed_with_warnings`：文件已生成，但有悬空端口、无方向、漏引用等材料本身或输入规格问题。
- `partial`：部分格式不可用，其他实际成果保留。
- `failed`：关键输入或结构校验失败，不声明不存在的图稿。

自动检查不能代替科学审读。特别是 PDF 文本可提取性、复杂字体替换和小尺寸视觉可读性，若环境缺少相应工具会在 `export_checks.json` 标为待人工确认。
