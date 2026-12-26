# Deployment and Operations

Production runs as a single FastAPI service behind Nginx.

Runtime layout:

- app directory: `/home/ubuntu/trenddeck`
- service: `trenddeck.service`
- refresh timer: `trenddeck-refresh.timer`
- refresh job: `trenddeck-refresh.service`
- reverse proxy: Nginx port 80 to `127.0.0.1:8000`

Data layout:

- `local/market/us_daily.sqlite` (Git-ignored) is the primary EOD US-equity store, updated daily by `scripts/sync-market-massive.py` (Massive Grouped Daily bars, splits, and monthly reference ticker metadata).
- `data/stock/*.csv` is Git-ignored and used only as an optional on-demand Tiingo CSV fallback (when `refresh=true` is invoked explicitly, e.g. for OTC tickers omitted by Massive).
- `data/trade/alerts.json`, `data/trade/alerts_snapshot.json`, `data/trade/watchlist.json`, `data/trade/notes.json`, and `trenddeck/resources/universes/{sp500,ndx100}.json` are Git-tracked and staged by the scheduled refresh job.
- MCP credentials and `MASSIVE_API_KEY` live only in the Git-ignored local `local/.env` (mode 600 on Linux). Installation creates a random MCP token when missing and preserves it on subsequent updates; see `docs/config.env.example`.
- `local/secrets.toml` contains the migrated Tiingo keys (used by `get_realtime_quote` and on-demand `refresh=true`); reference material lives in `local/ref/`. All of `local/` is Git-ignored.
- `.venv/` is generated on each machine and is ignored by Git.

Install or update the server units:

```bash
cd /home/ubuntu/trenddeck
bash scripts/update-server.sh
```

`scripts/update-server.sh` runs `git pull --ff-only`, installs or updates Python dependencies, writes the systemd unit files, restarts `trenddeck.service`, and enables `trenddeck-refresh.timer`.

Scheduled refresh:

- timer: `trenddeck-refresh.timer`
- schedule: `Tue..Sat 09:20:00 Asia/Shanghai` (explicit Beijing time, with up to 2 minutes of randomized delay — safely after Massive's 20:15 America/New_York EOD publish in both winter EST 09:15 CST and summer EDT 08:15 CST)
- script: `scripts/refresh-and-push.sh`

The refresh script:

- pulls the latest Git commit with `git pull --ff-only`
- runs the installer if files outside `data/` changed, updating dependencies, local file migrations and systemd units before restarting `trenddeck.service`
- shares `local/maintenance.lock` with manual deployment so the two jobs cannot change Git or data concurrently
- runs `scripts/sync-market-massive.py --daily --sync-tickers-if-older-than 30 --evaluate-alerts` to incrementally sync full-US-market EOD bars, splits, monthly ticker metadata, and local watchlist alerts into `local/market/us_daily.sqlite` and `data/trade/alerts*.json`
- runs `scripts/update-index-constituents.py --if-older-than-days 30` to refresh saved S&P 500 and Nasdaq-100 constituent lists monthly
- stages `data/trade/alerts.json`, `data/trade/alerts_snapshot.json`, `data/trade/watchlist.json`, `data/trade/notes.json`, and `trenddeck/resources/universes` (no daily price CSVs are committed)
- commits changed alert, watchlist, note, or constituent metadata as `Update daily alerts and market metadata YYYY-MM-DD`
- pushes back to GitHub

Manual refresh & on-demand Tiingo fallback:

- Scheduled and default EOD reads come from `local/market/us_daily.sqlite` (raw immutable Massive bars + causal split adjustment on read; does not overwrite history when splits occur).
- Explicit on-demand refreshes (`get_symbol_report(refresh=true)` or `scripts/refresh-cache.py`) still query Tiingo and replace that symbol's local Git-ignored CSV history with Tiingo's current adjusted OHLCV series (preserving split/dividend consistency for that fallback cache).

```bash
sudo systemctl start trenddeck-refresh.service
journalctl -u trenddeck-refresh.service -n 120 --no-pager
```

Status checks:

```bash
systemctl status trenddeck.service --no-pager
journalctl -u trenddeck.service -n 120 --no-pager
systemctl list-timers trenddeck-refresh.timer --no-pager
systemctl status trenddeck-refresh.timer --no-pager
```

GitHub write access is provided by a server-side SSH deploy key with write access enabled. The remote should use SSH:

```bash
git remote get-url origin
ssh -T git@github.com
```

## 从旧目录升级

首次升级到 `data/` 布局时，先停止旧服务和刷新定时器，再拉取代码，避免旧进程在 Git
移动文件期间写回 `.cache/` 或 `.trade/`：

```bash
cd /home/ubuntu/trenddeck
sudo systemctl stop trenddeck-refresh.timer trenddeck.service
git pull --ff-only
bash scripts/install-server-systemd.sh
```

安装脚本会安装 `pyproject.toml`，检查并迁移遗留的本机文件，再启动服务和定时器。
已被 Git 跟踪的文件会随提交迁移；迁移脚本处理剩余文件：

- `.cache/*_history.csv` → `data/stock/*_history.csv`
- `.cache/alerts_snapshot.json` → `data/trade/alerts_snapshot.json`
- `.trade/*` → `data/trade/*`

可以先单独预览迁移，不写任何文件：

```bash
.venv/bin/python scripts/migrate-data.py --dry-run
```

确认服务停止后，去掉 `--dry-run` 即可执行。相同内容会合并；同名不同内容会在迁移前
报错并停止，保留两边文件。重复运行不会重复搬运。Git 拉取若提示本机有未提交数据，
先正常提交或备份并解决冲突，不要用强制覆盖来跳过。

后续可直接使用 `bash scripts/update-server.sh`，它会在拉取前停止服务，完成后恢复。

## 自定义数据目录

默认数据根目录是项目的 `data/`。可在项目 `local/.env` 或进程环境中设置
`TRENDDECK_DATA_DIR=/srv/trenddeck-data`，其中直接包含 `stock/`、`trade/`，
应用、导入、迁移和刷新脚本使用同一配置。相对路径相对于项目根目录解析。
显式的进程环境变量优先于 `local/.env`；旧版本若设置过该变量，需要按新的目录含义检查路径。

Git 自动提交只覆盖项目内选定的 `data/trade` 文件与 `trenddeck/resources/universes`（不包含 `local/market/us_daily.sqlite` 或 `data/stock/*.csv`）。
使用项目外的数据目录时，应单独安排数据备份。
