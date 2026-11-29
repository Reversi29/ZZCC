## 2026-11-29 15:30 漂移护栏巡检

- 检测结果：神经元 239 / 边 844 / 权重均值 0.465，training_count 15，
  strengthened 73 / penalized 36（比值 0.49 < 1.3），无致命漂移。
- eval 12/12 达标 → 按 --baseline-if-healthy 语义重建基线。
- **脚本缺陷（未改脚本）**：`write_file()` 用 `sh -c "...heredoc..."` 传参，
  198KB 网络 JSON 触发 `exec /usr/bin/sh: argument list too long`（ARG_MAX 限制），
  导致 build_baseline() 崩溃、退出码 1，基线未落盘。
- **绕过方案**：改用 stdin 管道 `docker exec -i nebula-interface sh -c 'cat > ...' < file`
  完成基线写入；stats 归零用容器内 python3 json.dump。
- 落盘后校验：baseline == network（239 神经元 / 844 边，全等），
  stats.training_count=0。复跑 --check 确认「✓ 无致命漂移」。
- 旧基线已备份为 snn_network_baseline_pre_rebuild_<ts>.json（容器内）。
- 建议后续把 write_file 改为 base64+stdin 或 `docker cp`，避免大文件写入再失败。
