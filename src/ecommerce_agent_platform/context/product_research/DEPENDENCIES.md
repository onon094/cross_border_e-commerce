# 本模块依赖记录（不改根依赖文件）

- 核心业务：Python 标准库（urllib / decimal / json / re），无第三方硬依赖。
- 页面：streamlit（独立运行端口 8502）。
- 测试：pytest；Streamlit AppTest 随 streamlit 提供。
- 可选真实采集依赖（缺失时安全降级 Mock 并标注原因）：
  - pytrends：Google Trends 优先路径；缺失时尝试公开 explore/widgetdata 接口。
  - httpx / beautifulsoup4：老师参考版所用；本实现用 urllib + 正则谨慎解析，未硬依赖。
- 本地验证 venv 位于包外（~/pr-venv），不提交；streamlit 1.69.0 / pytest 9.2.0（实测安装）。
- 严禁提交任何密钥、Cookie、代理凭据或真实隐私数据；本模块不使用代理凭据。
