# Linux 主服部署与 8765 切换手册（Rocky Linux 9.8 · `192.168.10.97`）

## 目录规划（全部落在 `/home` 大分区）

```text
/home/docker/app/bid-2/
├── deploy/                # 放本目录 docker-compose.yml / .env / *.sh
├── pgdata/                # PostgreSQL 18 数据目录（全新空库 company_bid_prod）
├── store/                 # 受控文件根（原件/OCR缓存/Word/检查点/日志）
├── models/bge-small-zh-v1.5/  # 本地离线向量模型（~91MB）
├── import/                # 后续线下拷贝进来的公司合同/资质原件（容器内路径 /data/import）
├── secrets/               # deepseek.key、dashscope.key（chmod 600，不入备份）
├── seed/                  # 放 tenderparse.db（首次启动自动同步 6 个旧账号）
└── backups/               # 每日一致性备份输出目录
```

---

## 一、导入离线镜像与目录初始化

1. 将本机打包生成的离线发布目录上传到 `/home/docker/app/bid-2/`，在 Linux 上导入镜像：
   ```bash
   cd /home/docker/app/bid-2
   docker load -i company-bid-images.tar.gz
   # 检查镜像：应看到 company-bid:latest 与 postgres:18-bookworm
   docker images | grep -E 'company-bid|postgres'
   ```
2. 初始化宿主机目录并自动生成 `.env` 随机密钥：
   ```bash
   chmod +x init-host.sh backup.sh
   ./init-host.sh /home/docker/app/bid-2
   ```
3. 准备必需文件：
   - 写入密钥（单行纯 Key，不要多余空格/换行）：
     ```bash
     printf '%s' 'sk-你的DeepSeek密钥' > /home/docker/app/bid-2/secrets/deepseek.key
     printf '%s' 'sk-你的百炼密钥'     > /home/docker/app/bid-2/secrets/dashscope.key
     chmod 600 /home/docker/app/bid-2/secrets/*.key
     ```
   - 复制模型目录：确保 `/home/docker/app/bid-2/models/bge-small-zh-v1.5/model.onnx` 与 `tokenizer.json` 存在（发布包内已附带）。
   - 同步旧版 6 个账号：将 `tenderparse.db` 拷贝至 `/home/docker/app/bid-2/seed/tenderparse.db`。
4. 编辑 `/home/docker/app/bid-2/.env`：
   - 填入 Windows 刷域服务器的实际局域网地址：`COMPANY_BID_WPS_REMOTE_URL=http://<Windows-IP>:18766`
   - 记下自动生成的 `COMPANY_BID_WPS_REMOTE_TOKEN`，将其配置到 Windows 服务器 `wps-node/.env` 的 `WPS_NODE_TOKEN`。
   - 确认 `COMPANY_BID_LEGACY_PBKDF2_ITERATIONS` 与旧容器 `app/services/users.py` 中的 `ITERATIONS` 数值一致。

---

## 二、测试验证与无缝切换 8765 端口

### 方案 A（推荐：先停旧版直接启 8765，保留旧容器便于秒回滚）
```bash
# 1. 仅停止旧容器（不删除，随时可 docker start 恢复）
docker stop ai-tender-parse-app-1

# 2. 启动新版全套服务（自动执行 PG 迁移 + 同步 6 个旧账号）
cd /home/docker/app/bid-2
docker compose up -d

# 3. 查看迁移与账号同步日志
docker logs company-bid-migrate
docker compose ps
```

### 方案 B（想先双开验证再切端口）
- 先把 `.env` 里 `APP_PORT` 改为 `8766`，`docker compose up -d` 后访问 `http://192.168.10.97:8766` 验收登录、WPS 刷域和建标。
- 验收无误后停掉旧版并切回 `8765`：
  ```bash
  docker stop ai-tender-parse-app-1
  sed -i 's/^APP_PORT=.*/APP_PORT=8765/' .env
  docker compose up -d api
  ```

### 一键回滚旧版（如需）
```bash
cd /home/docker/app/bid-2 && docker compose stop api
docker start ai-tender-parse-app-1
```

---

## 三、日常运维速查

- **检查远端 Windows WPS 节点连通性（从 API 容器内部测）**：
  ```bash
  source /home/docker/app/bid-2/.env
  docker exec company-bid-api curl -fsS -H "X-WPS-Token: ${COMPANY_BID_WPS_REMOTE_TOKEN}" "${COMPANY_BID_WPS_REMOTE_URL}/health?probe=1"
  ```
- **检查内网 GPU OCR 连通性**：
  ```bash
  docker exec company-bid-api curl -fsS http://192.168.1.91:9000/health
  ```
- **查看日志**：
  ```bash
  docker compose logs -f --tail=100 api worker-generation
  ```
- **线下拷贝公司合同资料导入**：
  将整理好的资料文件夹拷到 `/home/docker/app/bid-2/import/` 下，在网页「公司档案中心 → 同步本地目录」里填入 `/data/import/<子目录>` 即可扫描入库（原图不出内网，直接走 `192.168.1.91:9000` GPU OCR）。
- **一致性备份**：
  ```bash
  /home/docker/app/bid-2/backup.sh
  ```
