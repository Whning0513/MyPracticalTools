# gpuGrabber (`gpu-grab`)

面向共享多卡服务器的**轻量、可靠、Agent 友好**的 GPU 等待与自动塞入队列。  
你只需提交任务即可脱手（挂起排队）；一旦空闲 GPU 满足条件，后台守护进程会自动将任务塞进空闲卡运行。

---

## 核心特性与安全红线

- **硬锁定 GPU 4, 5, 6, 7**：代码级白名单 `ALLOWED_GPUS = (4, 5, 6, 7)`。任何涉及 **GPU 0, 1, 2, 3** 的提交都会立即报错拒绝（`exit 2`），`nvidia-smi` 查询也只限定 `-i 4,5,6,7`。
- **绝对非抢占**：绝不 kill、reset 或干扰任何外部进程；仅在卡确认空闲后，通过注入 `CUDA_VISIBLE_DEVICES` 隔离启动本队列任务。
- **动态按卡数抢卡 + 不重叠并发**：支持 `-n 1` / `-n 2`（4–7 中谁先空就塞谁）或 `--gpus 4,5`（固定卡号）；不同任务的卡集不重叠时自动并行。
- **防抖门禁**：默认要求 `memory.used <= 1000 MiB`、`util <= 5%`、无外部 compute PID，且**连续 2 次采样（间隔 5s）**均空闲才派发，避免他人训练间隙误抢。
- **零第三方依赖 + 崩溃可恢复**：仅依赖 Python 3.10+ 标准库与 `nvidia-smi`；SQLite（WAL）持久化队列，独立进程组 + 退出码文件，终端断开或守护进程重启都不丢状态。
- **Agent 友好**：一条 `submit` 自动拉起后台守护进程并立即返回结构化信息；全命令支持 `--json`，stdout 纯净、stderr 零噪音。

---

## 安装

直接把脚本包装到 `PATH` 中（推荐指向系统 `/usr/bin/python3`，避免受项目虚拟环境污染）：

```bash
mkdir -p ~/bin
cat > ~/bin/gpu-grab <<'EOF'
#!/usr/bin/env bash
exec /usr/bin/python3 /path/to/MyPracticalTools/gpuGrabber/gpu_grab.py "$@"
EOF
chmod +x ~/bin/gpu-grab
```

验证安装：

```bash
gpu-grab status
```

---

## 快速上手

### 1. 提交任务（自动拉起后台 daemon，立即返回）

```bash
# 动态抢任意 1 张空闲卡（从 4,5,6,7 中选）
gpu-grab submit -n 1 --name eval-a -- python eval.py --split test

# 动态抢 2 张空闲卡，执行 shell 命令（支持管道、&&、重定向等）
gpu-grab submit -n 2 --name train-2gpu --cmd 'bash scripts/train.sh --lr 1e-4'

# 指定固定卡号（必须是 4,5,6,7 的子集）
gpu-grab submit --gpus 4,5,6,7 --name train-4gpu -- bash scripts/train_4gpu.sh

# 串联依赖：等任务 #1 成功后再排队（若 #1 失败，#2 自动标记为 SKIPPED）
gpu-grab submit -n 1 --after 1 --name eval-after-train -- python eval.py
```

> **提示**：提交时会自动快照当前工作目录（`cwd`）及常用环境变量（`PATH`、`VIRTUAL_ENV`、`CONDA_PREFIX`、`PYTHONPATH`、`HF_HOME` 等），启动时自动注入：
> - `CUDA_VISIBLE_DEVICES=<分配到的物理卡号>`（例如 `5` 或 `5,7`）
> - `GPU_GRAB_GPUS=<分配到的物理卡号>`
> - `GPU_GRAB_JOB_ID=<任务 ID>`

### 2. 查看 GPU 4–7 状态与队列

```bash
gpu-grab status          # 人类可读视图
gpu-grab status --json   # 结构化 JSON（推荐给脚本 / Agent）
gpu-grab status --all    # 查看更多历史任务
```

### 3. 查看日志、等待完成、取消任务

```bash
gpu-grab logs 1 -n 80    # 查看任务 #1 日志最后 80 行
gpu-grab logs 1 -f       # 实时跟踪日志直到任务结束

gpu-grab wait 1          # 阻塞等待任务 #1 结束，并以任务的退出码退出
gpu-grab wait 1 --timeout 3600 --json

gpu-grab cancel 1        # 取消排队中的任务（PENDING -> CANCELLED）
gpu-grab cancel 1 --kill # 终止自己运行中的任务进程组（绝不碰外部进程）
```

---

## 进阶用法

### 1. 多卡任务“先空卡占位”（可选，默认关闭）

等待 4 卡任务时，如果担心先空出来的 1–2 张卡被别人插队，可开启 `--hold-partial`（复用 `resourceKeeper/gpu_vram_guard.py` 在 4–7 中已空闲的卡上短暂占住显存，凑齐后再释放显存并等待 CUDA 回收完毕才启动任务）：

```bash
gpu-grab submit --gpus 4,5,6,7 --hold-partial \
  --guard-python /path/to/torch-env/bin/python \
  --guard-vram-mib 40960 \
  --name full-4gpu -- bash train_4gpu.sh
```

### 2. 自定义阈值与状态目录

```bash
# 自定义空闲门禁与状态目录
GPU_GRABBER_HOME=~/.local/state/my_queue \
gpu-grab submit -n 1 --max-mem-mib 2000 --max-util 10 -- python run.py

# 后台守护进程管理（通常无需手动操作，submit 会自动拉起）
gpu-grab daemon status
gpu-grab daemon stop
gpu-grab daemon start
```

---

## Agent 使用指南（Codex / Claude Code / 自动化脚本）

1. **遵循 POSIX 分隔符**：`gpu-grab` 自身参数放在 `--` 之前，业务命令放在 `--` 之后。
2. **提交并获取句柄**：
   ```bash
   gpu-grab submit -n 1 --name exp1 --json -- python train.py
   ```
   返回 JSON 包含 `job.id`、`job.status`、`job.log_path`、`daemon_running`。
3. **非阻塞轮询状态**：
   ```bash
   gpu-grab status --json
   ```
   可直接读取 `gpus`（每张卡的 `index`、`idle`、`mem_used_mib`、`util_percent`、`allocated_job_id`）和 `jobs`（`id`、`status`、`allocated_gpus`、`exit_code`、`note`）。
4. **需要同步等待时**：使用 `gpu-grab wait <id> --json` 或 `gpu-grab submit ... --wait --json`。

---

## 命令速查表

| 子命令 | 用途 | 常用参数 |
| --- | --- | --- |
| `submit` | 提交任务并自动拉起后台 daemon | `-n N` / `--gpus 4,5`、`--name`、`--cwd`、`--after ID`、`--env K=V`、`--cmd`、`--wait`、`--json` |
| `status` | 查看 GPU 4–7 状态与队列 | `--all`、`--limit N`、`--json` |
| `logs <id>` | 查看任务日志 | `-n LINES`、`-f` |
| `wait <id>` | 等待任务结束并透传退出码 | `--timeout SEC`、`--json` |
| `cancel <id>` | 取消排队或终止自己的运行中任务 | `--kill`、`--json` |
| `daemon` | 手动管理后台守护进程 | `start` / `stop` / `status` / `run` |

---

## 状态文件位置

默认位于 `~/.local/state/gpu_grabber/`（可用 `GPU_GRABBER_HOME` 或 `--state-dir` 覆盖）：

- `queue.db`：SQLite 任务队列（WAL 模式）
- `logs/job-<id>.log`：每个任务的合并 stdout/stderr 日志
- `meta/job-<id>.exit.json`：任务退出码记录（daemon 重启可恢复）
- `daemon.json` / `daemon.log` / `daemon.lock`：守护进程状态、日志与单实例锁

## 运行测试

```bash
python3 -m unittest discover -s gpuGrabber/tests -v
```
