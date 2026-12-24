# Freehand Support for Herdr

让 Herdr 把 Freehand 当成真正的 coding agent：在侧边栏和 `herdr agent list` 里显示 `freehand` 及 `working` / `idle` / `blocked` 状态。

## 原理

- 向 `~/.freehand/config.json` 的 `hooks.on_session_start` 安装一条 hook。
- hook 在 Freehand 启动/切换会话时拉起后台 watcher。
- watcher 跟随会话的 `log/journal.jsonl`（立即感知用户消息 → `working`）和 `.state/meta.json`（`idle` → `idle`；`error`/`context_full`/`stopped_*` → `blocked`），通过 `herdr pane report-agent` 上报；Freehand 进程退出时调用 `release-agent`。
- 状态源固定为 `--source freehand --agent freehand`，`seq` 持久化递增。

## 安装

```sh
herdr plugin link /home/gem/project/herdr_freehand_support
herdr plugin action invoke freehand-support.install
herdr plugin action invoke freehand-support.status
```

之后新开的 Freehand 会话自动上报；当前已启动的 Freehand 会话需要重启或新开会话后生效。

## 卸载

```sh
herdr plugin action invoke freehand-support.uninstall
herdr plugin unlink freehand-support
```

只移除本插件写入的 hook 条目，保留 `~/.freehand/config.json` 里的其他配置和其他 hook。

## 验证

```sh
herdr agent list
herdr pane get "$HERDR_PANE_ID"
python3 -m unittest discover -s tests -v
```

测试覆盖：安装幂等/卸载保留其他 hook、交互与无头会话状态流转、`blocked` 消息、`resume` 参数与 seq 递增、退出 release。

## 已知限制（Herdr 0.9.5）

`agent_session_id` / `agent_session_path` 只对官方 `herdr:*` source 落库（`src/agent_resume.rs` 的 `is_official_agent_source`），自定义 `freehand` 的会话引用在 0.9.5 不显示；状态上报与 `working`/`idle`/`blocked` 不受影响。`resume_argv`（`freehand --resume <session>`）仍按 hook authority 上报，供支持自定义会话引用的 Herdr 版本使用。

## License

[MIT](LICENSE)
