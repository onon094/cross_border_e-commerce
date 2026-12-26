#!/usr/bin/env bash
# 将已上传的发布包部署到 /opt/cross-border-demo。
# 只管理 cross-border-demo / cross-border-web-demo 两个 systemd 服务，
# 不触碰 Docker、Nginx 或主机上的其他既有服务。
set -euo pipefail

APP_DIR="/opt/cross-border-demo"
RELEASE_DIR="/opt/cross-border-demo-release"
TARBALL="/tmp/cross-border-demo-deploy.tar.gz"
STREAMLIT_UNIT="/etc/systemd/system/cross-border-demo.service"
WEB_UNIT="/etc/systemd/system/cross-border-web-demo.service"
GITHUB_SHA="${GITHUB_SHA:-unknown}"
GITHUB_REF_NAME="${GITHUB_REF_NAME:-unknown}"

if [[ ! -f "${TARBALL}" ]]; then
  echo "部署失败：未找到 ${TARBALL}" >&2
  exit 1
fi

if ! command -v python3.11 >/dev/null 2>&1; then
  echo "部署失败：远端未找到 python3.11。" >&2
  exit 1
fi

echo "开始部署 ${GITHUB_SHA} ${GITHUB_REF_NAME}"

# 先解压到暂存目录，确认压缩包有效后再改动 /opt/cross-border-demo。
rm -rf "${RELEASE_DIR}"
mkdir -p "${RELEASE_DIR}" "${APP_DIR}"
tar -xzf "${TARBALL}" -C "${RELEASE_DIR}"

if command -v rsync >/dev/null 2>&1; then
  # 同步代码并删除已移除文件，同时保留服务器上的 .venv。
  rsync -a --delete --exclude='.venv' "${RELEASE_DIR}/" "${APP_DIR}/"
else
  echo "远端未安装 rsync，改用 find/cp 同步并保留 ${APP_DIR}/.venv"
  find "${APP_DIR}" -mindepth 1 -maxdepth 1 ! -name '.venv' -exec rm -rf {} +
  cp -a "${RELEASE_DIR}/." "${APP_DIR}/"
  rm -rf "${RELEASE_DIR}"
fi

printf '%s %s\n' "${GITHUB_SHA}" "${GITHUB_REF_NAME}" > "${APP_DIR}/.deployed_commit"

if [[ ! -x "${APP_DIR}/.venv/bin/python" ]]; then
  python3.11 -m venv "${APP_DIR}/.venv"
fi

"${APP_DIR}/.venv/bin/python" -m pip install -q -r "${APP_DIR}/requirements.txt" \
  -i https://mirrors.aliyun.com/pypi/simple/

cat > "${STREAMLIT_UNIT}" <<'EOF'
[Unit]
Description=Cross-border demo Streamlit app
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/cross-border-demo
Environment=PYTHONPATH=/opt/cross-border-demo/src
Environment=PYTHONUNBUFFERED=1
ExecStart=/opt/cross-border-demo/.venv/bin/python -m streamlit run /opt/cross-border-demo/streamlit_app.py --server.address 0.0.0.0 --server.port 8501 --server.headless true --server.fileWatcherType none
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

cat > "${WEB_UNIT}" <<'EOF'
[Unit]
Description=Cross-border demo Route A web app
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/cross-border-demo
Environment=PYTHONPATH=/opt/cross-border-demo/src
Environment=PYTHONUNBUFFERED=1
ExecStart=/opt/cross-border-demo/.venv/bin/python /opt/cross-border-demo/run_web_demo.py --host 0.0.0.0 --port 8508
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable cross-border-demo.service cross-border-web-demo.service
systemctl restart cross-border-demo.service cross-border-web-demo.service

check_http_200() {
  local url="$1"
  local code
  code="$(curl -sS -o /dev/null -w '%{http_code}' --connect-timeout 3 --max-time 5 "${url}" || true)"
  [[ "${code}" == "200" ]]
}

deadline=$((SECONDS + 30))
streamlit_ok=0
web_ok=0
while (( SECONDS < deadline )); do
  if (( streamlit_ok == 0 )) && check_http_200 "http://127.0.0.1:8501/_stcore/health"; then
    streamlit_ok=1
  fi
  if (( web_ok == 0 )) && check_http_200 "http://127.0.0.1:8508/api/health"; then
    web_ok=1
  fi
  if (( streamlit_ok == 1 && web_ok == 1 )); then
    break
  fi
  sleep 2
done

if (( streamlit_ok != 1 || web_ok != 1 )); then
  echo "部署失败：健康检查未在 30 秒内全部返回 HTTP 200。" >&2
  echo "Streamlit 8501: $([[ ${streamlit_ok} -eq 1 ]] && echo ok || echo fail)" >&2
  echo "Web 8508: $([[ ${web_ok} -eq 1 ]] && echo ok || echo fail)" >&2
  systemctl --no-pager --full status cross-border-demo.service cross-border-web-demo.service || true
  exit 1
fi

rm -f "${TARBALL}" /tmp/cross-border-demo-deploy.sh
rm -rf "${RELEASE_DIR}"
echo "部署完成：${GITHUB_SHA} ${GITHUB_REF_NAME}"
echo "Streamlit: http://127.0.0.1:8501/_stcore/health"
echo "Web API: http://127.0.0.1:8508/api/health"
