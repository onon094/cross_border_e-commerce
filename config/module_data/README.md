# module_data 配置

本目录只保存 SWE 数据接入的非机密配置。

- `settings.json`：默认数据模式、分页上限、知识库路径。
- `import_schemas.json`：订单 / 库存 / 广告 / 结算 / 客户消息导入列定义。

凭据不得写入本目录。教学 ERP 使用 `ERP_BASE_URL`、`ERP_APP_ID`、`ERP_APP_SECRET`、`ERP_CA_BUNDLE`；知识库使用独立的 `KNOWLEDGE_API_KEY`（或 `DATA_LAB_API_KEY`）与 `KNOWLEDGE_BASE_URL`。
