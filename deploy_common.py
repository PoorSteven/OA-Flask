"""部署参数的唯一口径：gunicorn_conf.py / start.sh / Dockerfile 都从这里取默认值。

原先四套配置各写各的（4w2t / 2w / 4w2t / 4w2t），改一处必漂移三处。这里只放
「不依赖具体部署形态」的纯数字，脚本自己读：
  python -c "import deploy_common as d; print(d.WORKERS)"
shell 侧同一份（start.sh 顶部 WORKERS/TIMEOUT 默认值）请保持与本文件同步，
selftest 会校验两边数值一致，改一处忘了另一处会直接 FAIL。
"""

WORKERS = 4          # 进程数（内网单机够用；数据库连接池按 workers*threads 估算上限）
THREADS = 2          # 每进程线程数
TIMEOUT = 120        # worker 超时（秒）：查库+构建单据最慢路径留足余量
BIND = "0.0.0.0"     # 容器内必须 0.0.0.0；裸机走 Nginx 时可在 .env 里改 127.0.0.1
PORT = 5000


if __name__ == "__main__":
    # 供 Dockerfile 的 CMD 直接展开：gunicorn $(python -m deploy_common) app:app
    print(f"--bind {BIND}:{PORT} --workers {WORKERS} --threads {THREADS} --timeout {TIMEOUT}")
