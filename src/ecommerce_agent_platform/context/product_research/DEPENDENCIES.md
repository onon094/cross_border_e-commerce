# 本模块依赖记录（不改根依赖文件）

- 核心业务：Python 标准库（urllib / decimal / json / re），无第三方硬依赖。
- 页面：streamlit（独立运行端口 8502）。
- 测试：pytest；Streamlit AppTest 随 streamlit 提供。
- 在线采集依赖（三期：请 SWE 统一更新根依赖，本模块不改根依赖）：
  - pytrends（建议加入根依赖）：Google Trends 优先路径；缺失时尝试公开
    explore/widgetdata 接口并在失败原因标注「pytrends 未安装」。pytrends
    会传递引入 pandas/requests 等，由 SWE 按根依赖规范锁定版本。
  - httpx / beautifulsoup4：老师参考版所用；本实现用 urllib + 正则谨慎解析，
    未硬依赖，无需因本模块新增。
  - 三期口径：在线采集失败不降级 Mock、不填模拟数据；模拟仅用户主动选择。
- 本地验证 venv 位于包外（~/pr-venv），不提交；streamlit 1.69.0 / pytest 9.2.0（实测安装）。
- 严禁提交任何密钥、Cookie、代理凭据或真实隐私数据；本模块不使用代理凭据。
