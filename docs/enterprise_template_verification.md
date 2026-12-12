# 企业报告材料模板核查与 E2E 登记

分支：`feature/trl-fourth-revision`

## 仓库模板指纹（`scripts/fingerprint_enterprise_template.py`）

| 文件 | 大小（字节） | SHA-256 |
|------|----------------|---------|
| `data/templates/enterprise/企业报告材料-模板.docx` | 190109 | `9aca445cc3b4b2d2cbe7e5d186e7d9adafe6a0938a251f2daf207ea5fc2c6ea6` |
| `data/templates/enterprise/项目概况-模板.docx` | 48045 | `3b11a42ebc067eec2a4aae0b128872f0810f00382fc2e77d16a5a6156ba30604` |

`enterprise_docs.template_path('package')` 与仓库文件 **同一字节**（190109 / `9aca445c…c6ea6`）。

生产或便携式部署应通过下载接口或包内同路径文件比对 **字节一致** 或 **SHA-256 一致**。若不一致，在目标环境执行：

```bash
python scripts/prepare_enterprise_templates.py
```

## 自动化回归

```bash
python -m pytest tests/test_package_docx_structure.py tests/test_report_merge.py -q
```

## 手工 Word / WPS（上线前勾选）

- [ ] 系统下载「企业报告材料」→ Microsoft Word 填写第 1～3 章与附录 A/B → 上传成功
- [ ] 同上文件用 WPS 打开并另存为 `.docx` → 再次上传成功
- [ ] 申请导出完整报告：第 1～3 章无截断、第 4 章起由系统生成、附录无重复拆分
- [ ] 若上传失败，错误信息含段落序号、样式与判定依据

## Word COM 烟雾（Windows，可选）

```bash
python scripts/smoke_enterprise_package_word.py
```

**登记（本机）**：`smoke_enterprise_package_word.py` 已通过（Word 打开模板 → 保存 → `validate` + `split` 成功，chapters≈36KB / appendices≈185KB）。

**WPS**：无 CLI 自动化；上线前须按上文手工清单在 WPS 中另存后再上传验证。