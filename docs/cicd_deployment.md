# CI/CD 部署说明

本仓库在 `.github/workflows/ci-cd.yml` 中提供离线测试与 ECS 部署。`feat/mvp-integration-demo` 合入 `main` 后，`main` 会继承同一套流程。

## 触发条件

- 推送到 `main` 或 `feat/mvp-integration-demo`：先跑 CI，通过后再部署。
- 针对上述分支的 Pull Request：只跑 CI，不部署。
- 在 GitHub Actions 页面手动执行 `workflow_dispatch`：CI 通过后部署。

同一 `github.ref` 上的任务按 `ci-cd-${{ github.ref }}` 排队，且 `cancel-in-progress: false`，避免部署做到一半被取消。

## 需要配置的 GitHub Secrets

在仓库 **Settings → Secrets and variables → Actions** 中配置：

| Secret | 是否必填 | 说明 |
|---|---|---|
| `ECS_HOST` | 必填 | ECS 主机地址，例如 `8.146.239.11` |
| `ECS_SSH_KEY` | 与密码二选一，优先使用 | SSH 私钥全文 |
| `ECS_SSH_PASSWORD` | 与私钥二选一 | 无私钥时使用 `sshpass` 登录 |
| `ECS_USER` | 可选 | 默认 `root` |
| `ECS_PORT` | 可选 | 默认 `22` |

若 `ECS_HOST` 为空，或 `ECS_SSH_KEY` 与 `ECS_SSH_PASSWORD` 都为空，部署任务会立即失败并给出明确提示。日志不会打印密钥或密码。

## 两个 systemd 服务

部署脚本 `scripts/deploy_ecs.sh` 只安装、启用并重启下面两个服务，不会改动主机上的 Docker、Nginx 或其他既有服务。

| 服务 | 端口 | 作用 |
|---|---|---|
| `cross-border-demo.service` | `8501` | Streamlit 五模块统一入口 |
| `cross-border-web-demo.service` | `8508` | 路线 A Web 演示（`run_web_demo.py --host 0.0.0.0 --port 8508`） |

代码发布到 `/opt/cross-border-demo`，并保留该目录下的 `.venv`。当前提交会写入 `/opt/cross-border-demo/.deployed_commit`。部署结束前会检查：

- `http://127.0.0.1:8501/_stcore/health`
- `http://127.0.0.1:8508/api/health`

## 查看日志

登录 ECS 后执行：

```bash
journalctl -u cross-border-demo -f
journalctl -u cross-border-web-demo -f
```

查看最近一次部署记录：

```bash
cat /opt/cross-border-demo/.deployed_commit
systemctl status cross-border-demo cross-border-web-demo
```
